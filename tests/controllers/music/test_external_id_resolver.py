"""Tests for finding a track or album by an external id, in the library or on a music provider."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from contextlib import ExitStack, asynccontextmanager
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import aiohttp
import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import (
    EventType,
    ExternalID,
    MediaType,
    ProviderFeature,
    ProviderSharing,
    ProviderType,
)
from music_assistant_models.errors import (
    InvalidDataError,
    InvalidProviderID,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderPermissionDenied,
    ProviderUnavailableError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.media_items import Album, Track

from music_assistant.constants import EXTERNAL_ID_PROVIDER
from music_assistant.controllers.cache import use_cache
from music_assistant.controllers.metadata import MetaDataController
from music_assistant.controllers.music import MusicController
from music_assistant.controllers.music.constants import CACHE_CATEGORY_EXTERNAL_IDS
from music_assistant.controllers.provider_proxy.aggregate import AggregateEvidence
from music_assistant.helpers.external_ids import external_item_id, normalize_external_id
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.musicbrainz.models import (
    MusicBrainzArtist,
    MusicBrainzArtistCredit,
    MusicBrainzBarcodeRelease,
    MusicBrainzRecording,
    MusicBrainzRelation,
    MusicBrainzRelease,
    MusicBrainzReleaseGroup,
    MusicBrainzUrl,
)
from music_assistant.providers.musicbrainz.provider import MusicbrainzProvider
from tests.common import set_music_source_access, wait_for_cache_writes

from .helpers import ISRC, create_album, create_track, media_item_events

RECORDING_ID = "9e2ad5bc-c6f9-40d2-a36f-3122ee2072a3"
RELEASE_ID = "6b47c9a0-b9e1-3df9-a5e7-50a6ce0dbdbd"
RELEASE_GROUP_ID = "b1392450-e666-3926-a536-22c65f834433"
OTHER_RELEASE_GROUP_ID = "f5093c06-23e3-404f-aeaa-40f72885ee3a"
OTHER_ISRC = "GBUM71505078"
BARCODE = "634904032463"
SPOTIFY_TRACK_ID = "4uLU6hMCjMI75M1A2tKUQC"
SPOTIFY_TRACK_URL = f"https://open.spotify.com/track/{SPOTIFY_TRACK_ID}"
TIDAL_TRACK_ID = "77646168"
TIDAL_TRACK_URL = f"https://tidal.com/track/{TIDAL_TRACK_ID}"
SPOTIFY_ALBUM_ID = "7eyQXxuf2nGj9d2367Gi5f"
SPOTIFY_ALBUM_URL = f"https://open.spotify.com/album/{SPOTIFY_ALBUM_ID}"
TIDAL_ALBUM_ID = "79280548"

RECORDING_ITEM_ID = external_item_id(ExternalID.MB_RECORDING, RECORDING_ID)
RELEASE_ITEM_ID = external_item_id(ExternalID.MB_ALBUM, RELEASE_ID)

# the owner's private Spotify account, and the member's own accounts
THEIRS = "spotify_theirs"
MINE = "tidal_mine"
MY_SPOTIFY = "spotify_mine"
OWNER = User(user_id="user-owner", username="owner", role=UserRole.USER)
MEMBER = User(user_id="user-member", username="member", role=UserRole.USER)

# a provider or MusicBrainz that could not answer, which says nothing about the item
COULD_NOT_ANSWER = [
    RetriesExhausted("Not retrying, asked to wait 3600 seconds"),
    RateLimited("slow down", backoff_time=3600),
    ProviderUnavailableError("Qobuz is temporarily unavailable"),
]
# a source that timed out or whose connection broke down could not answer either, and is
# reported by name
UNREACHABLE = [
    TimeoutError(),
    aiohttp.ClientConnectionError("Connection reset by peer"),
    aiohttp.ClientPayloadError("Response payload is not completed"),
    aiohttp.ContentTypeError(MagicMock(), (), message="unexpected mimetype: text/html"),
]
# a MusicBrainz that answered with a server error could not answer either
SERVER_ERRORS = [
    pytest.param(aiohttp.ClientResponseError(MagicMock(), (), status=500), id="500"),
    pytest.param(aiohttp.ClientResponseError(MagicMock(), (), status=504), id="504"),
]
# the requests to MusicBrainz a lookup by a MusicBrainz id makes
MUSICBRAINZ_ROUTES = ["recording", "release", "release group", "edition"]
# a provider that answered, or can not be asked: it does not have the item
TRUE_MISSES = [
    MediaNotFoundError("gone"),
    NotImplementedError("no lookup by this id"),
    InvalidDataError("not a usable answer"),
    ProviderPermissionDenied("no access"),
]

# every request a music provider can be sent on the way
PROVIDER_REQUESTS = (
    "get_track",
    "get_album",
    "get_track_by_external_id",
    "get_album_by_external_id",
)


# ---------------------------------------------------------------------------
# builders
# ---------------------------------------------------------------------------


@pytest.fixture
async def music(mass_minimal: MusicAssistant) -> AsyncGenerator[MusicController]:
    """Return a music controller with a real library and cache, and no providers loaded."""
    controller = MusicController(mass_minimal)
    mass_minimal.music = controller
    mass_minimal.streams = MagicMock()
    mass_minimal.streams.audio_analysis.get_track_audio_metadata = AsyncMock(return_value=None)
    mass_minimal.metadata = MagicMock()
    # MusicBrainz as the real controller finds it: on the providers this server loaded
    type(mass_minimal.metadata).musicbrainz = PropertyMock(
        side_effect=lambda: mass_minimal.get_provider("musicbrainz")
    )
    await mass_minimal.cache._setup_database()
    await controller._setup_database()
    mass_minimal._providers = {}
    yield controller
    if controller._database:
        await controller._database.close()


def _provider(instance_id: str, *features: ProviderFeature) -> MagicMock:
    """Return a streaming provider that has no item and finds none by an external id."""
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = instance_id
    provider.domain = instance_id.split("_", maxsplit=1)[0]
    provider.name = provider.domain.title()
    provider.type = ProviderType.MUSIC
    provider.available = True
    provider.is_streaming_provider = True
    provider.supported_features = set(features)
    provider.supports_feature = lambda feature: feature in provider.supported_features
    provider.get_track = AsyncMock(side_effect=MediaNotFoundError("gone"))
    provider.get_album = AsyncMock(side_effect=MediaNotFoundError("gone"))
    provider.get_track_by_external_id = AsyncMock(return_value=None)
    provider.get_album_by_external_id = AsyncMock(return_value=None)
    return provider


def _has(item: Track | Album, isrc: str = ISRC) -> AsyncMock:
    """
    Return the external id lookup of a provider that has the item.

    As on a real provider a track is only found by its ISRC and an album by its barcode.

    :param item: The track or album the provider has.
    :param isrc: The ISRC the provider knows a track under.
    """
    known = (
        (ExternalID.ISRC, isrc)
        if isinstance(item, Track)
        else (ExternalID.BARCODE, normalize_external_id(ExternalID.BARCODE, BARCODE))
    )

    async def _lookup(external_id: str, external_id_type: ExternalID) -> Track | Album | None:
        asked = (external_id_type, normalize_external_id(external_id_type, external_id))
        return item if asked == known else None

    return AsyncMock(side_effect=_lookup)


def _track_provider(instance_id: str) -> MagicMock:
    """Return a streaming provider that looks tracks up by ISRC."""
    return _provider(instance_id, ProviderFeature.TRACK_BY_EXTERNAL_ID)


def _album_provider(instance_id: str) -> MagicMock:
    """Return a streaming provider that looks albums up by barcode."""
    return _provider(instance_id, ProviderFeature.ALBUM_BY_EXTERNAL_ID)


class _CachedService:
    """
    A streaming service whose lookups by external id keep their answers a week, as real ones do.

    Load its `provider`. `requests` are the lookups that reach the service; they find nothing
    unless told otherwise.
    """

    def __init__(self, music: MusicController, instance_id: str) -> None:
        """
        Initialize the service of a provider that looks tracks and albums up.

        :param music: The music controller under test, whose cache keeps the answers.
        :param instance_id: The instance id of the provider.
        """
        self.mass = music.mass
        self.instance_id = instance_id
        self.domain = instance_id.split("_", maxsplit=1)[0]
        self.requests = AsyncMock(return_value=None)
        provider = _provider(
            instance_id, ProviderFeature.TRACK_BY_EXTERNAL_ID, ProviderFeature.ALBUM_BY_EXTERNAL_ID
        )
        provider.get_track_by_external_id = AsyncMock(side_effect=self.get_track_by_external_id)
        provider.get_album_by_external_id = AsyncMock(side_effect=self.get_album_by_external_id)
        self.provider = provider

    @use_cache(3600 * 24 * 7)
    async def get_track_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Track | None:
        """Ask the service for the track an external id names."""
        return cast("Track | None", await self.requests(external_id, external_id_type))

    @use_cache(3600 * 24 * 7)
    async def get_album_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Album | None:
        """Ask the service for the album an external id names."""
        return cast("Album | None", await self.requests(external_id, external_id_type))


def _relations(urls: Sequence[str]) -> list[MusicBrainzRelation]:
    """Return streaming URL relations for the given links."""
    return [
        MusicBrainzRelation(type="free streaming", url=MusicBrainzUrl(resource=url)) for url in urls
    ]


def _credit(name: str) -> list[MusicBrainzArtistCredit]:
    """Return the artist credit of one artist."""
    artist = MusicBrainzArtist(id="a74b1b7f-71a5-4011-9441-d0b5e4122711", name=name, sort_name=name)
    return [MusicBrainzArtistCredit(name=name, artist=artist)]


def _recording(*, isrcs: Sequence[str] = (ISRC,), urls: Sequence[str] = ()) -> MusicBrainzRecording:
    """Return the recording under test, the track the helpers create."""
    return MusicBrainzRecording(
        id=RECORDING_ID,
        title="Test Track",
        artist_credit=_credit("Test Artist"),
        isrcs=list(isrcs),
        relations=_relations(urls),
    )


def _release(*, barcode: str | None = BARCODE, urls: Sequence[str] = ()) -> MusicBrainzRelease:
    """Return the release under test, the album the helpers create."""
    return MusicBrainzRelease(
        id=RELEASE_ID,
        title="Test Album",
        barcode=barcode,
        artist_credit=_credit("Test Artist"),
        relations=_relations(urls),
    )


def _load(
    music: MusicController,
    *providers: MagicMock,
    recording: MusicBrainzRecording | None = None,
    release: MusicBrainzRelease | None = None,
) -> MagicMock:
    """
    Load the music providers and a MusicBrainz provider, which is returned.

    :param music: The music controller under test.
    :param providers: The music providers to load, in the order they are asked.
    :param recording: The recording MusicBrainz knows; none unless given.
    :param release: The release MusicBrainz knows; none unless given.
    """
    unknown = InvalidDataError("unknown id")
    musicbrainz = MagicMock()
    musicbrainz.instance_id = musicbrainz.domain = "musicbrainz"
    musicbrainz.type = ProviderType.METADATA
    musicbrainz.available = True
    musicbrainz.get_recording_details = AsyncMock(
        return_value=recording, side_effect=None if recording else unknown
    )
    musicbrainz.get_release_details = AsyncMock(
        return_value=release, side_effect=None if release else unknown
    )
    music.mass._providers = {
        "musicbrainz": musicbrainz,
        **{provider.instance_id: provider for provider in providers},
    }
    return musicbrainz


def _record_aggregate_scopes(
    musicbrainz: MagicMock, lookup: str, options: list[dict[str, Any]] | None = None
) -> list[Any]:
    """
    Record the aggregate scopes the MusicBrainz mock opens, and the scope a lookup ran in.

    :param musicbrainz: The MusicBrainz provider mock.
    :param lookup: The name of the lookup method whose scope is recorded.
    :param options: When given, receives the keyword options each scope was opened with.
    :return: Each scope's kind and evidence as it opens, then the scope the lookup ran in.
    """
    scopes: list[Any] = []
    active: list[Any] = []

    @asynccontextmanager
    async def _scope(kind: MediaType, evidence: AggregateEvidence, **kwargs: Any) -> Any:
        if options is not None:
            options.append(kwargs)
        scopes.append((kind, evidence))
        active.append((kind, evidence))
        try:
            yield
        finally:
            active.pop()

    original = getattr(musicbrainz, lookup)

    async def _lookup(*args: Any) -> Any:
        scopes.append(("lookup in", active[-1] if active else None))
        return await original(*args)

    musicbrainz.aggregate_answer = MagicMock(side_effect=_scope)
    setattr(musicbrainz, lookup, AsyncMock(side_effect=_lookup))
    return scopes


def _requests(*providers: MagicMock) -> int:
    """Return how many requests the music providers were sent."""
    return sum(
        getattr(provider, request).await_count
        for provider in providers
        for request in PROVIDER_REQUESTS
    )


def _as_user(user: User | None) -> ExitStack:
    """Run the enclosed block as the given user (None for an internal caller)."""
    stack = ExitStack()
    for module in ("media.base", "controller"):
        stack.enter_context(
            patch(f"music_assistant.controllers.music.{module}.get_current_user", return_value=user)
        )
    return stack


def _private(owner: User) -> ProviderAccess:
    """Return the access record of a source only its owner may use."""
    return ProviderAccess(owner=owner.user_id, sharing=ProviderSharing.PRIVATE)


async def _resolve_recording(music: MusicController) -> Track | None:
    """Look the recording under test up."""
    return await music.tracks.get_item_by_external_id(RECORDING_ID, ExternalID.MB_RECORDING)


async def _resolve_isrc(music: MusicController) -> Track | None:
    """Look the track under test up by its ISRC."""
    return await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC)


async def _resolve_release(music: MusicController) -> Album | None:
    """Look the release under test up."""
    return await music.albums.get_item_by_external_id(RELEASE_ID, ExternalID.MB_ALBUM)


def _found_on(item: Track | Album | None) -> tuple[str, str]:
    """
    Return the provider item an item found by a MusicBrainz id is, as instance and item id.

    Such an item is stored, so it is handed out as its database row.

    :param item: The track or album the lookup returned.
    """
    assert item is not None
    assert item.provider == "library"
    (mapping,) = item.provider_mappings
    return mapping.provider_instance, mapping.item_id


# ---------------------------------------------------------------------------
# track by MusicBrainz recording id
# ---------------------------------------------------------------------------


async def test_recording_in_the_library_costs_no_request(music: MusicController) -> None:
    """A library track that carries the recording id is returned without asking anyone."""
    track = create_track("spotify_1", "t1")
    track.external_ids.add((ExternalID.MB_RECORDING, RECORDING_ID))
    library_track = await music.tracks.add_item_to_library(track)
    spotify = _track_provider("spotify_1")
    musicbrainz = _load(music, spotify, recording=_recording(urls=[SPOTIFY_TRACK_URL]))

    found = await _resolve_recording(music)

    assert found is not None
    assert (found.provider, found.item_id) == ("library", library_track.item_id)
    musicbrainz.get_recording_details.assert_not_awaited()
    assert _requests(spotify) == 0


async def test_recording_is_found_in_the_library_by_its_isrc(music: MusicController) -> None:
    """A library track with an ISRC of the recording costs the MusicBrainz lookup alone."""
    library_track = await music.tracks.add_item_to_library(create_track("spotify_1", "t1"))
    spotify = _track_provider("spotify_1")
    musicbrainz = _load(
        music, spotify, recording=_recording(isrcs=[OTHER_ISRC, ISRC], urls=[SPOTIFY_TRACK_URL])
    )

    found = await _resolve_recording(music)

    assert found is not None
    assert (found.provider, found.item_id) == ("library", library_track.item_id)
    musicbrainz.get_recording_details.assert_awaited_once_with(RECORDING_ID)
    assert _requests(spotify) == 0


async def test_library_track_of_another_name_is_not_taken_for_its_isrc(
    music: MusicController,
) -> None:
    """A library track that carries the ISRC but is another song gives way to the providers."""
    # the same ISRC and the same length, which the library alone takes for the same song
    other_song = await music.tracks.add_item_to_library(
        create_track("spotify_1", "t1", name="Another Song")
    )
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    tidal.get_track_by_external_id = _has(create_track("tidal_1", "t9"))
    _load(music, spotify, tidal, recording=_recording())

    found = await _resolve_recording(music)

    assert _found_on(found) == ("tidal_1", "t9")
    assert found is not None
    assert found.item_id != other_song.item_id
    other_song = await music.tracks.get_library_item(other_song.item_id)
    assert other_song.get_external_id(ExternalID.MB_RECORDING) is None
    assert {mapping.provider_instance for mapping in other_song.provider_mappings} == {"spotify_1"}


async def test_recording_is_fetched_through_its_link(music: MusicController) -> None:
    """A recording MusicBrainz links to a service of the user costs one request to it."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    spotify.get_track = AsyncMock(return_value=create_track("spotify_1", SPOTIFY_TRACK_ID))
    musicbrainz = _load(
        music, tidal, spotify, recording=_recording(urls=[TIDAL_TRACK_URL, SPOTIFY_TRACK_URL])
    )

    found = await _resolve_recording(music)

    assert _found_on(found) == ("spotify_1", SPOTIFY_TRACK_ID)
    musicbrainz.get_recording_details.assert_awaited_once_with(RECORDING_ID)
    spotify.get_track.assert_awaited_once_with(SPOTIFY_TRACK_ID)
    assert _requests(spotify, tidal) == 1


async def test_recording_routes_are_tried_in_order(music: MusicController) -> None:
    """MusicBrainz, the first link, then the ISRC on each provider until one has the track."""
    asked: list[str] = []

    def _answer(name: str, answer: Any) -> AsyncMock:
        async def _record(*_args: object) -> Any:
            asked.append(name)
            if isinstance(answer, Exception):
                raise answer
            return answer

        return AsyncMock(side_effect=_record)

    gone = MediaNotFoundError("gone")
    spotify, tidal, deezer = (
        _track_provider(instance_id) for instance_id in ("spotify_1", "tidal_1", "deezer_1")
    )
    spotify.get_track = _answer("spotify link", gone)
    tidal.get_track = _answer("tidal link", gone)
    spotify.get_track_by_external_id = _answer("spotify isrc", None)
    tidal.get_track_by_external_id = _answer("tidal isrc", create_track("tidal_1", "t9"))
    deezer.get_track_by_external_id = _answer("deezer isrc", create_track("deezer_1", "d9"))
    recording = _recording(isrcs=[OTHER_ISRC, ISRC], urls=[SPOTIFY_TRACK_URL, TIDAL_TRACK_URL])
    musicbrainz = _load(music, spotify, tidal, deezer, recording=recording)
    musicbrainz.get_recording_details = _answer("musicbrainz", recording)

    found = await _resolve_recording(music)

    assert _found_on(found) == ("tidal_1", "t9")
    assert asked == ["musicbrainz", "spotify link", "spotify isrc", "tidal isrc"]
    # one ISRC of the recording is looked up, so no provider is asked twice
    spotify.get_track_by_external_id.assert_awaited_once_with(OTHER_ISRC, ExternalID.ISRC)


async def test_linked_track_of_another_name_is_not_trusted(music: MusicController) -> None:
    """A link to a track that is not the recording gives way to the ISRC lookup."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    spotify.get_track = AsyncMock(
        return_value=create_track("spotify_1", SPOTIFY_TRACK_ID, name="Another Song")
    )
    tidal.get_track_by_external_id = _has(create_track("tidal_1", "t9"))
    _load(music, spotify, tidal, recording=_recording(urls=[SPOTIFY_TRACK_URL]))

    found = await _resolve_recording(music)

    assert _found_on(found) == ("tidal_1", "t9")
    spotify.get_track.assert_awaited_once_with(SPOTIFY_TRACK_ID)


async def test_isrc_answer_for_another_song_is_passed_over(music: MusicController) -> None:
    """A provider that answers the ISRC with another song is passed over for the next one."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    spotify.get_track_by_external_id = _has(create_track("spotify_1", "s9", name="Another Song"))
    tidal.get_track_by_external_id = _has(create_track("tidal_1", "t9"))
    _load(music, spotify, tidal, recording=_recording())

    found = await _resolve_recording(music)

    assert _found_on(found) == ("tidal_1", "t9")


async def test_provider_in_trouble_does_not_stop_the_isrc_lookup(music: MusicController) -> None:
    """A provider that can not answer is passed over for the next one."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    spotify.get_track_by_external_id = AsyncMock(side_effect=RetriesExhausted("rate limited"))
    tidal.get_track_by_external_id = _has(create_track("tidal_1", "t9"))
    _load(music, spotify, tidal, recording=_recording())

    found = await _resolve_recording(music)

    assert _found_on(found) == ("tidal_1", "t9")
    spotify.get_track_by_external_id.assert_awaited_once()


async def test_found_track_is_returned_as_its_library_track(music: MusicController) -> None:
    """A track found on a provider that the library already holds is the library track."""
    library_track = await music.tracks.add_item_to_library(
        create_track("spotify_1", SPOTIFY_TRACK_ID, isrc=OTHER_ISRC)
    )
    spotify = _track_provider("spotify_1")
    spotify.get_track = AsyncMock(return_value=create_track("spotify_1", SPOTIFY_TRACK_ID))
    _load(music, spotify, recording=_recording(urls=[SPOTIFY_TRACK_URL]))

    found = await _resolve_recording(music)

    assert found is not None
    assert (found.provider, found.item_id) == ("library", library_track.item_id)


async def test_recording_without_isrc_or_link_asks_no_provider(music: MusicController) -> None:
    """A recording that names neither a link nor an ISRC can not be asked for anywhere."""
    spotify = _track_provider("spotify_1")
    _load(music, spotify, recording=_recording(isrcs=["not-an-isrc"]))

    assert await _resolve_recording(music) is None
    assert _requests(spotify) == 0


async def test_recording_musicbrainz_does_not_know_is_not_found(music: MusicController) -> None:
    """A recording id MusicBrainz does not know is not found, with a message of its own."""
    spotify = _track_provider("spotify_1")
    musicbrainz = _load(music, spotify)

    assert await _resolve_recording(music) is None
    with pytest.raises(MediaNotFoundError) as excinfo:
        await music.tracks.get(RECORDING_ITEM_ID, EXTERNAL_ID_PROVIDER)

    assert excinfo.value.translation_key == "track_not_available_on_music_services"
    assert excinfo.value.translation_owner == "core.music"
    assert musicbrainz.get_recording_details.await_count == 2
    assert _requests(spotify) == 0


async def test_recording_needs_the_musicbrainz_provider(music: MusicController) -> None:
    """Without the MusicBrainz provider a recording can not be looked up at all."""
    _load(music, _track_provider("spotify_1"))
    del music.mass._providers["musicbrainz"]

    with pytest.raises(ProviderUnavailableError):
        await _resolve_recording(music)


async def test_malformed_musicbrainz_id_is_looked_up_nowhere(music: MusicController) -> None:
    """An id that can not be a MusicBrainz id is not sent to MusicBrainz or a provider."""
    spotify = _track_provider("spotify_1")
    musicbrainz = _load(music, spotify, recording=_recording())

    found = await music.tracks.get_item_by_external_id(
        f"../isrc/{RECORDING_ID}", ExternalID.MB_RECORDING
    )

    assert found is None
    musicbrainz.get_recording_details.assert_not_awaited()
    assert _requests(spotify) == 0


async def test_hidden_source_is_never_used(music: MusicController) -> None:
    """A library copy, a link and an ISRC lookup on another member's account are passed over."""
    await music.tracks.add_item_to_library(create_track(THEIRS, SPOTIFY_TRACK_ID))
    theirs, mine = _track_provider(THEIRS), _track_provider(MINE)
    theirs.get_track = AsyncMock(return_value=create_track(THEIRS, SPOTIFY_TRACK_ID))
    theirs.get_track_by_external_id = _has(create_track(THEIRS, "s9"))
    mine.get_track_by_external_id = _has(create_track(MINE, "t9"))
    _load(music, theirs, mine, recording=_recording(urls=[SPOTIFY_TRACK_URL]))
    set_music_source_access(music.mass, {THEIRS: _private(OWNER), MINE: _private(MEMBER)})

    with _as_user(MEMBER):
        found = await _resolve_recording(music)

    # the member's copy joins the row of the same track
    assert found is not None
    assert found.provider == "library"
    assert (MINE, "t9") in {
        (mapping.provider_instance, mapping.item_id) for mapping in found.provider_mappings
    }
    assert _requests(theirs) == 0


# ---------------------------------------------------------------------------
# track by ISRC
# ---------------------------------------------------------------------------


async def test_track_by_isrc_asks_the_library_then_the_providers(music: MusicController) -> None:
    """An ISRC is looked up in the library and then on the providers, never on MusicBrainz."""
    spotify, tidal, deezer = (
        _track_provider(instance_id) for instance_id in ("spotify_1", "tidal_1", "deezer_1")
    )
    tidal.get_track_by_external_id = _has(create_track("tidal_1", "t9"))
    musicbrainz = _load(music, spotify, tidal, deezer, recording=_recording())
    uri = f"external://track/{external_item_id(ExternalID.ISRC, ISRC)}"

    found = await music.get_item_by_uri(uri)

    assert (found.provider, found.item_id) == ("tidal_1", "t9")
    spotify.get_track_by_external_id.assert_awaited_once_with(ISRC, ExternalID.ISRC)
    tidal.get_track_by_external_id.assert_awaited_once_with(ISRC, ExternalID.ISRC)
    assert _requests(spotify, tidal, deezer) == 2

    library_track = await music.tracks.add_item_to_library(create_track("qobuz_1", "q1"))
    found = await music.get_item_by_uri(uri)

    assert (found.provider, found.item_id) == ("library", library_track.item_id)
    assert _requests(spotify, tidal, deezer) == 2
    musicbrainz.get_recording_details.assert_not_awaited()


# ---------------------------------------------------------------------------
# album by MusicBrainz release id, release group id and barcode
# ---------------------------------------------------------------------------


async def test_release_in_the_library_costs_no_request(music: MusicController) -> None:
    """A library album that carries the release id is returned without asking anyone."""
    library_album = await music.albums.add_item_to_library(
        create_album("spotify_1", "a1", external_ids={(ExternalID.MB_ALBUM, RELEASE_ID)})
    )
    spotify = _album_provider("spotify_1")
    musicbrainz = _load(music, spotify, release=_release(urls=[SPOTIFY_ALBUM_URL]))

    found = await _resolve_release(music)

    assert found is not None
    assert (found.provider, found.item_id) == ("library", library_album.item_id)
    musicbrainz.get_release_details.assert_not_awaited()
    assert _requests(spotify) == 0


async def test_release_is_fetched_through_its_link(music: MusicController) -> None:
    """A release costs one MusicBrainz lookup and one request to the service it links to."""
    spotify, tidal = _album_provider("spotify_1"), _album_provider("tidal_1")
    spotify.get_album = AsyncMock(return_value=create_album("spotify_1", SPOTIFY_ALBUM_ID))
    musicbrainz = _load(music, spotify, tidal, release=_release(urls=[SPOTIFY_ALBUM_URL]))

    found = await _resolve_release(music)

    assert _found_on(found) == ("spotify_1", SPOTIFY_ALBUM_ID)
    musicbrainz.get_release_details.assert_awaited_once_with(RELEASE_ID)
    spotify.get_album.assert_awaited_once_with(SPOTIFY_ALBUM_ID)
    assert _requests(spotify, tidal) == 1


async def test_release_is_read_through_the_aggregate_of_its_id(music: MusicController) -> None:
    """A release opened by its id is read through the provider proxy's aggregate of that id."""
    musicbrainz = _load(music, _album_provider("spotify_1"), release=_release())
    options: list[dict[str, Any]] = []
    scopes = _record_aggregate_scopes(musicbrainz, "get_release_details", options)

    await _resolve_release(music)

    scope = (MediaType.ALBUM, AggregateEvidence(mbid=RELEASE_ID))
    assert scopes == [scope, ("lookup in", scope)]
    assert options == [{"group_listing": False}]


async def test_recording_is_read_through_the_aggregate_of_its_id(music: MusicController) -> None:
    """A recording opened by its id is read through the provider proxy's aggregate of that id."""
    musicbrainz = _load(music, _track_provider("spotify_1"), recording=_recording())
    scopes = _record_aggregate_scopes(musicbrainz, "get_recording_details")

    await _resolve_recording(music)

    scope = (MediaType.TRACK, AggregateEvidence(mbid=RECORDING_ID))
    assert scopes == [scope, ("lookup in", scope)]


async def test_release_without_a_working_link_is_found_by_its_barcode(
    music: MusicController,
) -> None:
    """A release whose link is stale is looked up on the providers by its barcode."""
    spotify, tidal = _album_provider("spotify_1"), _album_provider("tidal_1")
    tidal_album = create_album("tidal_1", TIDAL_ALBUM_ID)
    tidal.get_album_by_external_id = _has(tidal_album)
    tidal.get_album = AsyncMock(return_value=tidal_album)
    _load(music, spotify, tidal, release=_release(urls=[SPOTIFY_ALBUM_URL]))

    found = await _resolve_release(music)

    assert _found_on(found) == ("tidal_1", TIDAL_ALBUM_ID)
    spotify.get_album.assert_awaited_once_with(SPOTIFY_ALBUM_ID)
    tidal.get_album_by_external_id.assert_awaited_once_with(BARCODE, ExternalID.BARCODE)


async def test_release_no_provider_has_is_not_found(music: MusicController) -> None:
    """A release none of the providers has, or MusicBrainz does not know, is not found."""
    spotify = _album_provider("spotify_1")
    _load(music, spotify, release=_release(urls=[SPOTIFY_ALBUM_URL]))

    assert await _resolve_release(music) is None
    with pytest.raises(MediaNotFoundError) as excinfo:
        await music.albums.get(RELEASE_ITEM_ID, EXTERNAL_ID_PROVIDER)
    assert excinfo.value.translation_key == "album_not_available_on_music_services"
    assert excinfo.value.translation_owner == "core.music"

    _load(music, spotify)
    assert await _resolve_release(music) is None


async def test_release_group_takes_the_release_group_route(music: MusicController) -> None:
    """A release group id in the external form is resolved by the release group route."""
    album = create_album("spotify_1", SPOTIFY_ALBUM_ID)
    _load(music, _album_provider("spotify_1"))
    item_id = external_item_id(ExternalID.MB_RELEASEGROUP, RELEASE_GROUP_ID)

    not_found = MediaNotFoundError("no provider has it")
    with patch.object(
        music.albums, "resolve_musicbrainz_release_group", AsyncMock(side_effect=not_found)
    ):
        assert (
            await music.albums.get_item_by_external_id(RELEASE_GROUP_ID, ExternalID.MB_RELEASEGROUP)
            is None
        )
        with pytest.raises(MediaNotFoundError) as excinfo:
            await music.albums.get(item_id, EXTERNAL_ID_PROVIDER)
    assert excinfo.value.translation_key == "album_not_available_on_music_services"

    with patch.object(
        music.albums, "resolve_musicbrainz_release_group", AsyncMock(return_value=album)
    ) as resolve:
        found = await music.get_item_by_uri(f"external://album/{item_id}")

    assert isinstance(found, Album)
    assert _found_on(found) == ("spotify_1", SPOTIFY_ALBUM_ID)
    assert [call.args for call in resolve.await_args_list] == [(RELEASE_GROUP_ID,)]


async def test_album_by_barcode_asks_the_library_then_the_providers(
    music: MusicController,
) -> None:
    """A barcode is looked up in the library and then on the providers, never on MusicBrainz."""
    spotify, tidal, deezer = (
        _album_provider(instance_id) for instance_id in ("spotify_1", "tidal_1", "deezer_1")
    )
    tidal.get_album_by_external_id = _has(create_album("tidal_1", TIDAL_ALBUM_ID))
    musicbrainz = _load(music, spotify, tidal, deezer, release=_release())
    item_id = external_item_id(ExternalID.BARCODE, BARCODE)

    found = await music.get_item(MediaType.ALBUM, item_id, EXTERNAL_ID_PROVIDER)

    assert (found.provider, found.item_id) == ("tidal_1", TIDAL_ALBUM_ID)
    assert _requests(spotify, tidal, deezer) == 2

    library_album = await music.albums.add_item_to_library(
        create_album("qobuz_1", "q1", external_ids={(ExternalID.BARCODE, BARCODE)})
    )
    found = await music.get_item(MediaType.ALBUM, item_id, EXTERNAL_ID_PROVIDER)

    assert (found.provider, found.item_id) == ("library", library_album.item_id)
    assert _requests(spotify, tidal, deezer) == 2
    musicbrainz.get_release_details.assert_not_awaited()


# ---------------------------------------------------------------------------
# the external item, opened through get_item and get
# ---------------------------------------------------------------------------


async def test_external_item_is_opened_through_get_item_and_get(music: MusicController) -> None:
    """An external item resolves by its uri, through the item command and the track command."""
    spotify = _track_provider("spotify_1")
    spotify.get_track = AsyncMock(return_value=create_track("spotify_1", SPOTIFY_TRACK_ID))
    _load(music, spotify, recording=_recording(urls=[SPOTIFY_TRACK_URL]))

    for found in (
        await music.get_item_by_uri(f"external://track/{RECORDING_ITEM_ID}"),
        await music.get_item(MediaType.TRACK, RECORDING_ITEM_ID, EXTERNAL_ID_PROVIDER),
        await music.tracks.get(RECORDING_ITEM_ID, EXTERNAL_ID_PROVIDER),
    ):
        assert isinstance(found, Track)
        assert _found_on(found) == ("spotify_1", SPOTIFY_TRACK_ID)


async def test_opening_an_external_library_item_refreshes_its_metadata(
    music: MusicController,
) -> None:
    """A library item opened by an external id gets its metadata refreshed like any other."""
    track = create_track("spotify_1", "t1")
    track.external_ids.add((ExternalID.MB_RECORDING, RECORDING_ID))
    await music.tracks.add_item_to_library(track)
    _load(music)
    schedule = cast("MagicMock", music.mass.metadata.schedule_update_metadata)

    await music.tracks.get(RECORDING_ITEM_ID, EXTERNAL_ID_PROVIDER, allow_update_metadata=False)
    schedule.assert_not_called()

    found = await music.tracks.get(RECORDING_ITEM_ID, EXTERNAL_ID_PROVIDER)
    schedule.assert_called_once_with(found)


async def test_only_an_album_in_the_library_gets_its_metadata_refreshed(
    music: MusicController,
) -> None:
    """An album stored outside the library is opened without a refresh, both ways, until added."""
    _load(music, _album_provider("spotify_1"))
    metadata = MetaDataController.__new__(MetaDataController)
    metadata.mass = MagicMock()
    refresh = metadata.mass.tasks.run_background_task
    cast(
        "MagicMock", music.mass.metadata
    ).schedule_update_metadata = metadata.schedule_update_metadata
    resolve = AsyncMock(return_value=create_album("spotify_1", SPOTIFY_ALBUM_ID))
    item_id = external_item_id(ExternalID.MB_RELEASEGROUP, RELEASE_GROUP_ID)

    with patch.object(music.albums, "resolve_musicbrainz_release_group", resolve):
        found = await music.albums.get(item_id, EXTERNAL_ID_PROVIDER, allow_update_metadata=True)
    await music.albums.get(found.item_id, "library", allow_update_metadata=True)

    assert found.provider == "library"
    refresh.assert_not_called()

    await music.albums.update_provider_mapping(
        found.item_id, "spotify_1", SPOTIFY_ALBUM_ID, in_library=True
    )
    await music.albums.get(item_id, EXTERNAL_ID_PROVIDER, allow_update_metadata=True)
    await music.albums.get(found.item_id, "library", allow_update_metadata=True)

    assert refresh.call_count == 2


@pytest.mark.parametrize("item_id", ["isrc", f"spotify:{SPOTIFY_TRACK_ID}", "isrc:not-an-isrc"])
async def test_malformed_external_item_id_is_refused(music: MusicController, item_id: str) -> None:
    """An item id that names no external id is refused before anything is looked up."""
    spotify = _track_provider("spotify_1")
    _load(music, spotify)

    with pytest.raises(InvalidProviderID):
        await music.get_item(MediaType.TRACK, item_id, EXTERNAL_ID_PROVIDER)

    assert _requests(spotify) == 0


async def test_item_on_a_metadata_provider_is_not_available(music: MusicController) -> None:
    """An album asked for on a provider without items of its own is not available."""
    musicbrainz = MagicMock(spec=MusicbrainzProvider)
    musicbrainz.instance_id = musicbrainz.domain = "musicbrainz"
    musicbrainz.type = ProviderType.METADATA
    musicbrainz.available = True
    music.mass._providers = {"musicbrainz": musicbrainz}

    with pytest.raises(ProviderUnavailableError, match="musicbrainz is not available"):
        await music.albums.get(RELEASE_GROUP_ID, "musicbrainz")
    with pytest.raises(ProviderUnavailableError, match="musicbrainz is not available"):
        await music.get_item(MediaType.ALBUM, RELEASE_GROUP_ID, "musicbrainz")


# ---------------------------------------------------------------------------
# remembering what an external id was found as
# ---------------------------------------------------------------------------


async def test_found_item_is_remembered(music: MusicController) -> None:
    """What an id was found as is fetched by its own id the next time, with no lookup."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    tidal_track = create_track("tidal_1", "t9")
    tidal.get_track_by_external_id = _has(tidal_track)
    tidal.get_track = AsyncMock(return_value=tidal_track)
    _load(music, spotify, tidal)

    assert await _resolve_isrc(music) is tidal_track
    assert _requests(spotify, tidal) == 2

    assert await _resolve_isrc(music) is tidal_track

    spotify.get_track_by_external_id.assert_awaited_once()
    tidal.get_track_by_external_id.assert_awaited_once()
    tidal.get_track.assert_awaited_once_with("t9")


async def test_remembered_item_added_to_the_library_is_the_library_item(
    music: MusicController,
) -> None:
    """Once the remembered item is in the library, it is returned from there."""
    spotify = _track_provider("spotify_1")
    # found by the ISRC asked for, while it carries another one
    spotify_track = create_track("spotify_1", SPOTIFY_TRACK_ID, isrc=OTHER_ISRC)
    spotify.get_track_by_external_id = _has(spotify_track)
    _load(music, spotify)

    assert await _resolve_isrc(music) is spotify_track
    library_track = await music.tracks.add_item_to_library(spotify_track)
    found = await _resolve_isrc(music)

    assert found is not None
    assert (found.provider, found.item_id) == ("library", library_track.item_id)
    spotify.get_track_by_external_id.assert_awaited_once()
    spotify.get_track.assert_not_awaited()


async def test_remembered_item_the_service_dropped_is_looked_up_again(
    music: MusicController,
) -> None:
    """A remembered item its service no longer has is forgotten and the id looked up again."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    tidal_track = create_track("tidal_1", "t9")
    tidal.get_track_by_external_id = _has(tidal_track)
    _load(music, spotify, tidal)
    assert await _resolve_isrc(music) is tidal_track

    # Tidal dropped the track and no service has it: the id is looked up again and not found
    tidal.get_track_by_external_id = AsyncMock(return_value=None)
    assert await _resolve_isrc(music) is None
    tidal.get_track.assert_awaited_once_with("t9")
    tidal.get_track_by_external_id.assert_awaited_once()

    # what Tidal dropped is forgotten, so it is not asked for again
    assert await _resolve_isrc(music) is None
    tidal.get_track.assert_awaited_once()
    assert tidal.get_track_by_external_id.await_count == 2

    # and once Spotify has the track, that is what is remembered
    spotify_track = create_track("spotify_1", "s9")
    spotify.get_track_by_external_id = _has(spotify_track)
    spotify.get_track = AsyncMock(return_value=spotify_track)
    assert await _resolve_isrc(music) is spotify_track
    assert await _resolve_isrc(music) is spotify_track
    spotify.get_track.assert_awaited_once_with("s9")
    spotify.get_track_by_external_id.assert_awaited_once()


async def test_remembered_item_is_served_through_the_users_own_account(
    music: MusicController,
) -> None:
    """What one member found is fetched for another member through that member's account."""
    theirs, my_spotify = _track_provider(THEIRS), _track_provider(MY_SPOTIFY)
    theirs.get_track_by_external_id = _has(create_track(THEIRS, SPOTIFY_TRACK_ID))
    my_spotify.get_track = AsyncMock(return_value=create_track(MY_SPOTIFY, SPOTIFY_TRACK_ID))
    _load(music, theirs, my_spotify)
    set_music_source_access(music.mass, {THEIRS: _private(OWNER), MY_SPOTIFY: _private(MEMBER)})

    with _as_user(OWNER):
        found = await _resolve_isrc(music)
    assert found is not None
    assert found.provider == THEIRS

    with _as_user(MEMBER):
        found = await _resolve_isrc(music)

    assert found is not None
    assert found.provider == MY_SPOTIFY
    theirs.get_track_by_external_id.assert_awaited_once()
    my_spotify.get_track.assert_awaited_once_with(SPOTIFY_TRACK_ID)
    my_spotify.get_track_by_external_id.assert_not_awaited()


async def test_remembered_item_on_a_hidden_service_is_not_handed_out(
    music: MusicController,
) -> None:
    """What one member found on a service another member has no account of is looked up anew."""
    theirs, mine = _track_provider(THEIRS), _track_provider(MINE)
    theirs.get_track_by_external_id = _has(create_track(THEIRS, SPOTIFY_TRACK_ID))
    mine.get_track_by_external_id = _has(create_track(MINE, "t9"))
    _load(music, theirs, mine)
    set_music_source_access(music.mass, {THEIRS: _private(OWNER), MINE: _private(MEMBER)})

    with _as_user(OWNER):
        found = await _resolve_isrc(music)
    assert found is not None
    assert found.provider == THEIRS

    with _as_user(MEMBER):
        found = await _resolve_isrc(music)

    assert found is not None
    assert (found.provider, found.item_id) == (MINE, "t9")
    assert _requests(theirs) == 1


# ---------------------------------------------------------------------------
# storing an album found by a MusicBrainz id
# ---------------------------------------------------------------------------


async def test_album_found_by_its_release_group_is_stored_outside_the_library(
    music: MusicController,
) -> None:
    """An album found by its release group is stored under it, and found there the next time."""
    _load(music, _album_provider("spotify_1"))
    resolve = AsyncMock(return_value=create_album("spotify_1", SPOTIFY_ALBUM_ID))

    with (
        patch.object(music.albums, "resolve_musicbrainz_release_group", resolve),
        patch.object(music.mass, "signal_event") as signal_event,
    ):
        found = await music.albums.get_item_by_external_id(
            RELEASE_GROUP_ID, ExternalID.MB_RELEASEGROUP
        )
        again = await music.albums.get_item_by_external_id(
            RELEASE_GROUP_ID, ExternalID.MB_RELEASEGROUP
        )

    assert _found_on(found) == ("spotify_1", SPOTIFY_ALBUM_ID)
    assert found is not None
    assert found.get_external_id(ExternalID.MB_RELEASEGROUP) == RELEASE_GROUP_ID
    assert again is not None
    assert again.item_id == found.item_id
    resolve.assert_awaited_once()
    # the library and its clients see no new album
    assert not any(mapping.in_library for mapping in found.provider_mappings)
    assert await music.albums.library_count() == 0
    assert await music.albums.library_items() == []
    assert EventType.MEDIA_ITEM_ADDED not in media_item_events(signal_event)
    # the row takes the place of the cache, and a discography finds it by its release group
    await wait_for_cache_writes(music.mass)
    assert (
        await music.mass.cache.get(
            music.albums._external_id_cache_key(RELEASE_GROUP_ID, ExternalID.MB_RELEASEGROUP),
            provider=music.domain,
            category=CACHE_CATEGORY_EXTERNAL_IDS,
        )
        is None
    )
    stored = await music.albums.get_library_items_by_external_id_batch(
        ExternalID.MB_RELEASEGROUP, [RELEASE_GROUP_ID]
    )
    assert stored[RELEASE_GROUP_ID].item_id == found.item_id


async def test_library_album_found_by_a_musicbrainz_id_is_given_that_id(
    music: MusicController,
) -> None:
    """A library album a release is found as gets the release id, and stays in the library."""
    album = create_album("spotify_1", SPOTIFY_ALBUM_ID)
    for mapping in album.provider_mappings:
        mapping.in_library = True
    library_album = await music.albums.add_item_to_library(album)
    spotify = _album_provider("spotify_1")
    musicbrainz = _load(music, spotify, release=_release(urls=[SPOTIFY_ALBUM_URL]))

    found = await _resolve_release(music)
    again = await _resolve_release(music)

    assert found is not None
    assert again is not None
    assert found.item_id == again.item_id == library_album.item_id
    assert again.get_external_id(ExternalID.MB_ALBUM) == RELEASE_ID
    musicbrainz.get_release_details.assert_awaited_once()
    assert _requests(spotify) == 0
    assert await music.albums.library_count() == 1


async def test_album_found_by_a_musicbrainz_id_keeps_its_own_id_of_that_type(
    music: MusicController,
) -> None:
    """An album that carries a release id of its own is stored with that id, not the one asked."""
    own_release_id = "0d4f6a1c-5b8e-4c2a-9f3d-7e6b5a4c3d2e"
    spotify = _album_provider("spotify_1")
    spotify.get_album = AsyncMock(
        return_value=create_album(
            "spotify_1", SPOTIFY_ALBUM_ID, external_ids={(ExternalID.MB_ALBUM, own_release_id)}
        )
    )
    musicbrainz = _load(music, spotify, release=_release(urls=[SPOTIFY_ALBUM_URL]))

    found = await _resolve_release(music)
    again = await _resolve_release(music)

    assert _found_on(found) == ("spotify_1", SPOTIFY_ALBUM_ID)
    assert found is not None
    assert found.get_external_id(ExternalID.MB_ALBUM) == own_release_id
    # the release asked for is remembered instead, so the next lookup asks no one
    assert again is not None
    assert again.item_id == found.item_id
    musicbrainz.get_release_details.assert_awaited_once()
    spotify.get_album.assert_awaited_once()


async def test_library_album_carrying_another_release_id_is_remembered_for_the_one_asked(
    music: MusicController,
) -> None:
    """A library album found for a release it carries no id of is returned again, unasked."""
    own_release_id = "0d4f6a1c-5b8e-4c2a-9f3d-7e6b5a4c3d2e"
    album = create_album(
        "spotify_1", SPOTIFY_ALBUM_ID, external_ids={(ExternalID.MB_ALBUM, own_release_id)}
    )
    for mapping in album.provider_mappings:
        mapping.in_library = True
    library_album = await music.albums.add_item_to_library(album)
    spotify = _album_provider("spotify_1")
    release = _release(urls=[SPOTIFY_ALBUM_URL])
    release.release_group = MusicBrainzReleaseGroup(id=RELEASE_GROUP_ID, title="Test Album")
    musicbrainz = _load(music, spotify, release=release)

    found = await _resolve_release(music)
    again = await _resolve_release(music)

    assert found is not None
    assert again is not None
    assert found.item_id == again.item_id == library_album.item_id
    assert again.get_external_id(ExternalID.MB_ALBUM) == own_release_id
    assert again.get_external_id(ExternalID.MB_RELEASEGROUP) == RELEASE_GROUP_ID
    musicbrainz.get_release_details.assert_awaited_once()
    assert _requests(spotify) == 0


@pytest.mark.parametrize(
    ("own_group_id", "stored_group_id"),
    [(None, RELEASE_GROUP_ID), (OTHER_RELEASE_GROUP_ID, OTHER_RELEASE_GROUP_ID)],
    ids=["given the release's group", "keeps its own group"],
)
async def test_album_found_by_its_release_is_stored_under_the_release_group(
    music: MusicController, own_group_id: str | None, stored_group_id: str
) -> None:
    """An album found by a release id carries the release's group id, unless it has its own."""
    spotify = _album_provider("spotify_1")
    spotify.get_album = AsyncMock(
        return_value=create_album(
            "spotify_1",
            SPOTIFY_ALBUM_ID,
            external_ids={(ExternalID.MB_RELEASEGROUP, own_group_id)} if own_group_id else None,
        )
    )
    release = _release(urls=[SPOTIFY_ALBUM_URL])
    release.release_group = MusicBrainzReleaseGroup(id=RELEASE_GROUP_ID, title="Test Album")
    _load(music, spotify, release=release)

    found = await _resolve_release(music)

    assert _found_on(found) == ("spotify_1", SPOTIFY_ALBUM_ID)
    assert found is not None
    assert found.get_external_id(ExternalID.MB_ALBUM) == RELEASE_ID
    assert found.get_external_id(ExternalID.MB_RELEASEGROUP) == stored_group_id
    # so an artist discography lists it under its group
    stored = await music.albums.get_library_items_by_external_id_batch(
        ExternalID.MB_RELEASEGROUP, [stored_group_id]
    )
    assert stored[stored_group_id].item_id == found.item_id


async def test_stored_album_whose_copy_is_gone_is_looked_up_again(
    music: MusicController,
) -> None:
    """A stored album its service no longer has is looked up again, and the new copy joins it."""
    spotify, tidal = _album_provider("spotify_1"), _album_provider("tidal_1")
    spotify.get_album = AsyncMock(return_value=create_album("spotify_1", SPOTIFY_ALBUM_ID))
    musicbrainz = _load(music, spotify, tidal, release=_release(urls=[SPOTIFY_ALBUM_URL]))
    stored = await _resolve_release(music)
    assert stored is not None

    # Spotify dropped the album, as listing its tracks found out; Tidal has it by its barcode
    await music.albums.update_provider_mapping(
        stored.item_id, "spotify_1", SPOTIFY_ALBUM_ID, available=False
    )
    spotify.get_album = AsyncMock(side_effect=MediaNotFoundError("gone"))
    tidal_album = create_album("tidal_1", TIDAL_ALBUM_ID)
    tidal.get_album_by_external_id = _has(tidal_album)
    tidal.get_album = AsyncMock(return_value=tidal_album)
    found = await _resolve_release(music)
    again = await _resolve_release(music)

    assert found is not None
    assert again is not None
    assert found.item_id == again.item_id == stored.item_id
    assert {
        (mapping.provider_instance, mapping.item_id, mapping.available)
        for mapping in again.provider_mappings
    } == {("spotify_1", SPOTIFY_ALBUM_ID, False), ("tidal_1", TIDAL_ALBUM_ID, True)}
    # the link to the dropped album is checked once more, and the healed row ends the lookups
    spotify.get_album.assert_awaited_once_with(SPOTIFY_ALBUM_ID)
    assert musicbrainz.get_release_details.await_count == 2


async def test_library_album_whose_copy_is_gone_is_still_found_by_its_id(
    music: MusicController,
) -> None:
    """A library album is found by its id even when its copy is gone, as before."""
    album = create_album(
        "spotify_1", SPOTIFY_ALBUM_ID, external_ids={(ExternalID.MB_ALBUM, RELEASE_ID)}
    )
    for mapping in album.provider_mappings:
        mapping.in_library = True
        mapping.available = False
    library_album = await music.albums.add_item_to_library(album)
    musicbrainz = _load(music, _album_provider("spotify_1"), release=_release())

    found = await _resolve_release(music)

    assert found is not None
    assert found.item_id == library_album.item_id
    musicbrainz.get_release_details.assert_not_awaited()


async def test_album_stored_through_a_hidden_service_is_found_anew(
    music: MusicController,
) -> None:
    """An album one member found on a service another member can not use is looked up anew."""
    _load(music, _album_provider(THEIRS), _album_provider(MINE))
    set_music_source_access(music.mass, {THEIRS: _private(OWNER), MINE: _private(MEMBER)})
    resolve = AsyncMock(
        side_effect=[create_album(THEIRS, SPOTIFY_ALBUM_ID), create_album(MINE, TIDAL_ALBUM_ID)]
    )

    with patch.object(music.albums, "resolve_musicbrainz_release_group", resolve):
        with _as_user(OWNER):
            theirs = await music.albums.get_item_by_external_id(
                RELEASE_GROUP_ID, ExternalID.MB_RELEASEGROUP
            )
        with _as_user(MEMBER):
            mine = await music.albums.get_item_by_external_id(
                RELEASE_GROUP_ID, ExternalID.MB_RELEASEGROUP
            )
        with _as_user(OWNER):
            theirs_again = await music.albums.get_item_by_external_id(
                RELEASE_GROUP_ID, ExternalID.MB_RELEASEGROUP
            )

    assert _found_on(theirs) == (THEIRS, SPOTIFY_ALBUM_ID)
    assert resolve.await_count == 2
    # the member's copy joins the row of the same album, which serves both members from then on
    assert theirs is not None
    assert mine is not None
    assert theirs_again is not None
    assert mine.item_id == theirs_again.item_id == theirs.item_id
    assert {(mapping.provider_instance, mapping.item_id) for mapping in mine.provider_mappings} == {
        (THEIRS, SPOTIFY_ALBUM_ID),
        (MINE, TIDAL_ALBUM_ID),
    }


# ---------------------------------------------------------------------------
# storing a track found by its recording id
# ---------------------------------------------------------------------------


async def test_track_found_by_its_recording_is_stored_outside_the_library(
    music: MusicController,
) -> None:
    """A track found by its recording id is stored under it, and found there the next time."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    tidal.get_track_by_external_id = _has(create_track("tidal_1", "t9"))
    musicbrainz = _load(music, spotify, tidal, recording=_recording())

    with patch.object(music.mass, "signal_event") as signal_event:
        found = await _resolve_recording(music)
        again = await _resolve_recording(music)

    assert _found_on(found) == ("tidal_1", "t9")
    assert found is not None
    assert found.get_external_id(ExternalID.MB_RECORDING) == RECORDING_ID
    assert again is not None
    assert again.item_id == found.item_id
    musicbrainz.get_recording_details.assert_awaited_once()
    assert _requests(spotify, tidal) == 2
    # the library and its clients see no new track
    assert not any(mapping.in_library for mapping in found.provider_mappings)
    assert await music.tracks.library_count() == 0
    assert await music.tracks.library_items() == []
    assert EventType.MEDIA_ITEM_ADDED not in media_item_events(signal_event)
    # the row takes the place of the cache, and an artist's top tracks find it by its id
    await wait_for_cache_writes(music.mass)
    assert (
        await music.mass.cache.get(
            music.tracks._external_id_cache_key(RECORDING_ID, ExternalID.MB_RECORDING),
            provider=music.domain,
            category=CACHE_CATEGORY_EXTERNAL_IDS,
        )
        is None
    )
    stored = await _stored_recording(music)
    assert stored is not None
    assert stored.item_id == found.item_id


async def test_stored_track_whose_copy_is_gone_is_looked_up_again(
    music: MusicController,
) -> None:
    """A stored track its service no longer has is looked up again, and the new copy joins it."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    spotify.get_track = AsyncMock(return_value=create_track("spotify_1", SPOTIFY_TRACK_ID))
    musicbrainz = _load(music, spotify, tidal, recording=_recording(urls=[SPOTIFY_TRACK_URL]))
    stored = await _resolve_recording(music)
    assert stored is not None

    # Spotify dropped the track, as playing it found out; Tidal has it by its ISRC
    await music.tracks.update_provider_mapping(
        stored.item_id, "spotify_1", SPOTIFY_TRACK_ID, available=False
    )
    spotify.get_track = AsyncMock(side_effect=MediaNotFoundError("gone"))
    tidal.get_track_by_external_id = _has(create_track("tidal_1", "t9"))
    found = await _resolve_recording(music)
    again = await _resolve_recording(music)

    assert found is not None
    assert again is not None
    assert found.item_id == again.item_id == stored.item_id
    assert {
        (mapping.provider_instance, mapping.item_id, mapping.available)
        for mapping in again.provider_mappings
    } == {("spotify_1", SPOTIFY_TRACK_ID, False), ("tidal_1", "t9", True)}
    # the link to the dropped track is checked once more, and the healed row ends the lookups
    spotify.get_track.assert_awaited_once_with(SPOTIFY_TRACK_ID)
    assert musicbrainz.get_recording_details.await_count == 2


# ---------------------------------------------------------------------------
# an id no service has
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("media_type", "external_id", "external_id_type"),
    [
        pytest.param(MediaType.TRACK, ISRC, ExternalID.ISRC, id="isrc"),
        pytest.param(MediaType.ALBUM, BARCODE, ExternalID.BARCODE, id="barcode"),
        pytest.param(MediaType.TRACK, RECORDING_ID, ExternalID.MB_RECORDING, id="recording"),
    ],
)
async def test_id_no_service_has_is_asked_for_once(
    music: MusicController, media_type: MediaType, external_id: str, external_id_type: ExternalID
) -> None:
    """An id no service has costs each service one request, however often it is looked up."""
    spotify, tidal = _CachedService(music, "spotify_1"), _CachedService(music, "tidal_1")
    _load(music, spotify.provider, tidal.provider, recording=_recording())
    controller = music.get_controller(media_type)

    assert await controller.get_item_by_external_id(external_id, external_id_type) is None
    await wait_for_cache_writes(music.mass)
    assert await controller.get_item_by_external_id(external_id, external_id_type) is None

    assert spotify.requests.await_count == tidal.requests.await_count == 1


@pytest.mark.parametrize("error", COULD_NOT_ANSWER)
async def test_service_that_could_not_answer_is_asked_again(
    music: MusicController, error: MusicAssistantError
) -> None:
    """A service that could not answer is asked again, while one that answered is not."""
    spotify, tidal = _CachedService(music, "spotify_1"), _CachedService(music, "tidal_1")
    spotify.requests.side_effect = [error, None]
    _load(music, spotify.provider, tidal.provider)

    with pytest.raises(type(error)) as excinfo:
        await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC)
    assert excinfo.value is error
    await wait_for_cache_writes(music.mass)
    assert await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC) is None
    await wait_for_cache_writes(music.mass)

    assert spotify.requests.await_count == 2
    assert tidal.requests.await_count == 1


async def test_service_added_later_is_still_asked(music: MusicController) -> None:
    """A service added after an id was not found is asked for it, and what it has is found."""
    spotify = _CachedService(music, "spotify_1")
    _load(music, spotify.provider)
    assert await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC) is None
    await wait_for_cache_writes(music.mass)

    tidal = _CachedService(music, "tidal_1")
    tidal.requests = _has(create_track("tidal_1", "t9"))
    _load(music, spotify.provider, tidal.provider)
    found = await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC)
    await wait_for_cache_writes(music.mass)

    assert found is not None
    assert (found.provider, found.item_id) == ("tidal_1", "t9")
    assert spotify.requests.await_count == tidal.requests.await_count == 1


async def test_another_members_own_service_is_still_asked(music: MusicController) -> None:
    """An id one member's own service does not have is still asked for on another member's."""
    theirs, mine = _CachedService(music, THEIRS), _CachedService(music, MY_SPOTIFY)
    _load(music, theirs.provider, mine.provider)
    set_music_source_access(music.mass, {THEIRS: _private(OWNER), MY_SPOTIFY: _private(MEMBER)})

    with _as_user(OWNER):
        assert await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC) is None
    await wait_for_cache_writes(music.mass)
    assert (theirs.requests.await_count, mine.requests.await_count) == (1, 0)

    with _as_user(MEMBER):
        assert await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC) is None
    await wait_for_cache_writes(music.mass)
    assert (theirs.requests.await_count, mine.requests.await_count) == (1, 1)

    for user in (OWNER, MEMBER):
        with _as_user(user):
            assert await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC) is None
    assert (theirs.requests.await_count, mine.requests.await_count) == (1, 1)


# ---------------------------------------------------------------------------
# a provider or MusicBrainz that could not answer
# ---------------------------------------------------------------------------


async def _remembered(music: MusicController) -> dict[str, str] | None:
    """Return what is kept for the ISRC under test."""
    kept: dict[str, str] | None = await music.mass.cache.get(
        music.tracks._external_id_cache_key(ISRC, ExternalID.ISRC),
        provider=music.domain,
        category=CACHE_CATEGORY_EXTERNAL_IDS,
    )
    return kept


async def _stored_recording(music: MusicController) -> Track | None:
    """Return the track stored under the recording under test, if any."""
    stored = await music.tracks.get_library_items_by_external_id_batch(
        ExternalID.MB_RECORDING, [RECORDING_ID]
    )
    return stored.get(RECORDING_ID)


@pytest.mark.parametrize("error", COULD_NOT_ANSWER)
async def test_provider_that_could_not_answer_is_not_a_miss(
    music: MusicController, error: MusicAssistantError
) -> None:
    """A track no provider has, while one of them could not say, is not "not available"."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    spotify.get_track_by_external_id = AsyncMock(side_effect=error)
    _load(music, spotify, tidal, recording=_recording())

    with pytest.raises(type(error)) as excinfo:
        await _resolve_recording(music)
    assert excinfo.value is error
    # every provider was still asked, and the command for an external item says the same
    tidal.get_track_by_external_id.assert_awaited_once()
    with pytest.raises(type(error)):
        await music.get_item(MediaType.TRACK, RECORDING_ITEM_ID, EXTERNAL_ID_PROVIDER)
    assert await _stored_recording(music) is None

    # nothing was concluded, so the track is found once the provider answers again
    spotify_track = create_track("spotify_1", "s9")
    spotify.get_track_by_external_id = _has(spotify_track)
    assert _found_on(await _resolve_recording(music)) == ("spotify_1", "s9")


@pytest.mark.parametrize("error", TRUE_MISSES)
async def test_provider_without_the_item_stays_a_miss(
    music: MusicController, error: Exception
) -> None:
    """A provider that does not have the track, or can not look it up, leaves it not found."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    spotify.get_track = AsyncMock(side_effect=error)
    spotify.get_track_by_external_id = AsyncMock(side_effect=error)
    _load(music, spotify, tidal, recording=_recording(urls=[SPOTIFY_TRACK_URL]))

    assert await _resolve_recording(music) is None
    spotify.get_track.assert_awaited_once()
    tidal.get_track_by_external_id.assert_awaited_once()


@pytest.mark.parametrize("error", COULD_NOT_ANSWER)
async def test_linked_track_that_could_not_be_fetched_is_not_a_miss(
    music: MusicController, error: MusicAssistantError
) -> None:
    """A linked provider that could not answer is reported unless the ISRC finds the track."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    spotify.get_track = AsyncMock(side_effect=error)
    _load(music, spotify, tidal, recording=_recording(urls=[SPOTIFY_TRACK_URL]))

    with pytest.raises(type(error)) as excinfo:
        await _resolve_recording(music)
    assert excinfo.value is error
    tidal.get_track_by_external_id.assert_awaited_once()

    # without an ISRC to fall back on the outcome is the same
    _load(music, spotify, tidal, recording=_recording(isrcs=[], urls=[SPOTIFY_TRACK_URL]))
    with pytest.raises(type(error)):
        await _resolve_recording(music)
    assert await _stored_recording(music) is None

    tidal_track = create_track("tidal_1", "t9")
    tidal.get_track_by_external_id = _has(tidal_track)
    _load(music, spotify, tidal, recording=_recording(urls=[SPOTIFY_TRACK_URL]))
    assert _found_on(await _resolve_recording(music)) == ("tidal_1", "t9")


@pytest.mark.parametrize("error", COULD_NOT_ANSWER)
async def test_musicbrainz_that_could_not_answer_is_not_a_miss(
    music: MusicController, error: MusicAssistantError
) -> None:
    """A recording MusicBrainz could not be asked for is not "not available"."""
    spotify = _track_provider("spotify_1")
    musicbrainz = _load(music, spotify, recording=_recording())
    musicbrainz.get_recording_details = AsyncMock(side_effect=error)

    with pytest.raises(type(error)) as excinfo:
        await _resolve_recording(music)

    assert excinfo.value is error
    assert _requests(spotify) == 0
    assert await _stored_recording(music) is None


@pytest.mark.parametrize("error", COULD_NOT_ANSWER)
async def test_remembered_item_that_could_not_be_fetched_stays_remembered(
    music: MusicController, error: MusicAssistantError
) -> None:
    """A remembered item its service could not hand over is reported, and kept for later."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    tidal_track = create_track("tidal_1", "t9")
    tidal.get_track_by_external_id = _has(tidal_track)
    _load(music, spotify, tidal)
    assert await _resolve_isrc(music) is tidal_track
    kept = await _remembered(music)
    assert kept == {"provider_domain": "tidal", "item_id": "t9"}

    # Tidal can not answer and nobody else has the track
    tidal.get_track = AsyncMock(side_effect=error)
    tidal.get_track_by_external_id = AsyncMock(return_value=None)
    with pytest.raises(type(error)) as excinfo:
        await _resolve_isrc(music)
    assert excinfo.value is error
    assert await _remembered(music) == kept

    # once Tidal answers again the track is fetched by its own id, with no lookup
    tidal.get_track = AsyncMock(return_value=tidal_track)
    lookups = spotify.get_track_by_external_id.await_count
    assert await _resolve_isrc(music) is tidal_track
    assert spotify.get_track_by_external_id.await_count == lookups
    tidal.get_track.assert_awaited_once_with("t9")


@pytest.mark.parametrize("error", COULD_NOT_ANSWER)
async def test_another_provider_has_what_the_remembered_one_could_not_hand_over(
    music: MusicController, error: MusicAssistantError
) -> None:
    """A track another provider has is returned while the remembered one can not answer."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    tidal.get_track_by_external_id = _has(create_track("tidal_1", "t9"))
    _load(music, spotify, tidal)
    assert await _resolve_isrc(music) is not None

    tidal.get_track = AsyncMock(side_effect=error)
    tidal.get_track_by_external_id = AsyncMock(side_effect=error)
    spotify_track = create_track("spotify_1", "s9")
    spotify.get_track_by_external_id = _has(spotify_track)

    assert await _resolve_isrc(music) is spotify_track


@pytest.mark.parametrize("error", COULD_NOT_ANSWER)
async def test_release_a_provider_could_not_answer_for_is_not_a_miss(
    music: MusicController, error: MusicAssistantError
) -> None:
    """A release no provider has, while one of them could not say, is not "not available"."""
    spotify, tidal = _album_provider("spotify_1"), _album_provider("tidal_1")
    spotify.get_album = AsyncMock(side_effect=error)
    _load(music, spotify, tidal, release=_release(urls=[SPOTIFY_ALBUM_URL]))

    # the linked album could not be fetched and the barcode finds nothing
    with pytest.raises(type(error)) as excinfo:
        await _resolve_release(music)
    assert excinfo.value is error
    tidal.get_album_by_external_id.assert_awaited_once_with(BARCODE, ExternalID.BARCODE)

    # the barcode could not be looked up
    spotify.get_album = AsyncMock(side_effect=MediaNotFoundError("gone"))
    spotify.get_album_by_external_id = AsyncMock(side_effect=error)
    with pytest.raises(type(error)):
        await _resolve_release(music)

    # a provider that has the release settles it, whatever the one asked before it did
    tidal_album = create_album("tidal_1", TIDAL_ALBUM_ID)
    tidal.get_album_by_external_id = _has(tidal_album)
    tidal.get_album = AsyncMock(return_value=tidal_album)
    found = await _resolve_release(music)
    assert _found_on(found) == ("tidal_1", TIDAL_ALBUM_ID)


async def test_release_barcode_is_asked_for_until_a_provider_has_the_release(
    music: MusicController,
) -> None:
    """The providers are asked by barcode in turn, and no further once one has the release."""
    spotify, tidal, deezer = (
        _album_provider(instance_id) for instance_id in ("spotify_1", "tidal_1", "deezer_1")
    )
    spotify.get_album_by_external_id = _has(create_album("spotify_1", "s1", name="Another Album"))
    tidal_album = create_album("tidal_1", TIDAL_ALBUM_ID)
    tidal.get_album_by_external_id = _has(tidal_album)
    tidal.get_album = AsyncMock(return_value=tidal_album)
    deezer.get_album_by_external_id = _has(create_album("deezer_1", "d1"))
    _load(music, spotify, tidal, deezer, release=_release())

    found = await _resolve_release(music)

    assert _found_on(found) == ("tidal_1", TIDAL_ALBUM_ID)
    spotify.get_album_by_external_id.assert_awaited_once_with(BARCODE, ExternalID.BARCODE)
    deezer.get_album_by_external_id.assert_not_awaited()
    # the lookup that had it, and the fetch of the album it named
    assert _requests(tidal) == 2
    assert _requests(spotify, tidal, deezer) == 3


@pytest.mark.parametrize("error", [MediaNotFoundError("gone"), *COULD_NOT_ANSWER])
async def test_release_barcode_answer_that_can_not_be_fetched_is_passed_over(
    music: MusicController, error: MusicAssistantError
) -> None:
    """A provider that names the release by barcode but can not hand it over is no hit."""
    spotify, tidal = _album_provider("spotify_1"), _album_provider("tidal_1")
    spotify.get_album_by_external_id = _has(create_album("spotify_1", SPOTIFY_ALBUM_ID))
    spotify.get_album = AsyncMock(side_effect=error)
    tidal_album = create_album("tidal_1", TIDAL_ALBUM_ID)
    tidal.get_album_by_external_id = _has(tidal_album)
    tidal.get_album = AsyncMock(return_value=tidal_album)
    _load(music, spotify, tidal, release=_release())

    found = await _resolve_release(music)

    assert _found_on(found) == ("tidal_1", TIDAL_ALBUM_ID)
    spotify.get_album.assert_awaited_once_with(SPOTIFY_ALBUM_ID)


@pytest.mark.parametrize("error", COULD_NOT_ANSWER)
async def test_release_barcode_keeps_what_could_not_answer_past_a_failed_fetch(
    music: MusicController, error: MusicAssistantError
) -> None:
    """A provider that could not answer is not forgotten when a later answer is gone."""
    spotify, tidal = _album_provider("spotify_1"), _album_provider("tidal_1")
    spotify.get_album_by_external_id = AsyncMock(side_effect=error)
    tidal.get_album_by_external_id = _has(create_album("tidal_1", TIDAL_ALBUM_ID))
    _load(music, spotify, tidal, release=_release())

    with pytest.raises(type(error)) as excinfo:
        await _resolve_release(music)

    assert excinfo.value is error
    tidal.get_album.assert_awaited_once_with(TIDAL_ALBUM_ID)


def _error_id(error: Exception) -> str:
    """Return the test id of an error a source fails with."""
    return type(error).__name__


def _assert_unreachable(
    reported: ResourceTemporarilyUnavailable, error: Exception, source: str
) -> None:
    """Assert that a lookup reported a source that could not be reached, by name."""
    assert str(reported) == f"Could not reach {source}"
    assert reported.translation_key == "service_could_not_be_reached"
    assert reported.translation_args == [source]
    assert reported.translation_owner == "core.music"
    assert reported.__cause__ is error


def _musicbrainz_failing_with(music: MusicController, error: Exception, route: str) -> MagicMock:
    """
    Load a music provider and a MusicBrainz whose request of a route fails; return the provider.

    :param music: The music controller under test.
    :param error: The error the request fails with.
    :param route: One of MUSICBRAINZ_ROUTES.
    """
    spotify = _provider(
        "spotify_1", ProviderFeature.TRACK_BY_EXTERNAL_ID, ProviderFeature.ALBUM_BY_EXTERNAL_ID
    )
    musicbrainz = _load(music, spotify)
    musicbrainz.get_recording_details = AsyncMock(side_effect=error)
    musicbrainz.get_release_details = AsyncMock(side_effect=error)
    # an edition the barcode lookup could find, which MusicBrainz then can not be asked for
    edition = MusicBrainzBarcodeRelease(
        id=RELEASE_ID,
        release_group=MusicBrainzReleaseGroup(id=RELEASE_GROUP_ID, title="Test Album"),
        status="Official",
        barcode=BARCODE,
    )
    musicbrainz.browse_releases_by_release_group = AsyncMock(
        return_value=[edition], side_effect=None if route == "edition" else error
    )
    return spotify


async def _look_up_by_musicbrainz_id(music: MusicController, route: str) -> Track | Album | None:
    """Look the item of one of MUSICBRAINZ_ROUTES up by its MusicBrainz id."""
    if route == "recording":
        return await _resolve_recording(music)
    if route == "release":
        return await _resolve_release(music)
    return await music.albums.get_item_by_external_id(RELEASE_GROUP_ID, ExternalID.MB_RELEASEGROUP)


@pytest.mark.parametrize("error", UNREACHABLE, ids=_error_id)
async def test_provider_that_could_not_be_reached_is_reported_by_name(
    music: MusicController, error: Exception
) -> None:
    """A track no provider has, while one of them could not be reached, is not a miss."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    spotify.get_track_by_external_id = AsyncMock(side_effect=error)
    _load(music, spotify, tidal, recording=_recording())

    with pytest.raises(ResourceTemporarilyUnavailable) as excinfo:
        await _resolve_recording(music)
    _assert_unreachable(excinfo.value, error, "Spotify")
    tidal.get_track_by_external_id.assert_awaited_once()
    with pytest.raises(ResourceTemporarilyUnavailable):
        await music.get_item(MediaType.TRACK, RECORDING_ITEM_ID, EXTERNAL_ID_PROVIDER)
    assert await _stored_recording(music) is None

    # a provider that has the track settles it while the other still can not be reached
    tidal_track = create_track("tidal_1", "t9")
    tidal.get_track_by_external_id = _has(tidal_track)
    assert _found_on(await _resolve_recording(music)) == ("tidal_1", "t9")


@pytest.mark.parametrize("error", UNREACHABLE, ids=_error_id)
async def test_linked_provider_that_could_not_be_reached_is_reported(
    music: MusicController, error: Exception
) -> None:
    """A linked provider that could not be reached is reported unless the ISRC finds the track."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    spotify.get_track = AsyncMock(side_effect=error)
    _load(music, spotify, tidal, recording=_recording(urls=[SPOTIFY_TRACK_URL]))

    # which linked provider failed is not known, so no name is shown for it
    with pytest.raises(ResourceTemporarilyUnavailable) as excinfo:
        await _resolve_recording(music)
    assert str(excinfo.value) == "Could not reach the linked music provider"
    assert excinfo.value.translation_key == ResourceTemporarilyUnavailable.translation_key
    assert excinfo.value.translation_args == []
    assert excinfo.value.__cause__ is error
    tidal.get_track_by_external_id.assert_awaited_once()
    assert await _stored_recording(music) is None

    tidal_track = create_track("tidal_1", "t9")
    tidal.get_track_by_external_id = _has(tidal_track)
    assert _found_on(await _resolve_recording(music)) == ("tidal_1", "t9")


@pytest.mark.parametrize("error", UNREACHABLE, ids=_error_id)
async def test_remembered_provider_that_could_not_be_reached_is_reported(
    music: MusicController, error: Exception
) -> None:
    """A remembered item its service could not be reached for is reported, and kept."""
    spotify, tidal = _track_provider("spotify_1"), _track_provider("tidal_1")
    tidal_track = create_track("tidal_1", "t9")
    tidal.get_track_by_external_id = _has(tidal_track)
    _load(music, spotify, tidal)
    assert await _resolve_isrc(music) is tidal_track
    kept = await _remembered(music)

    tidal.get_track = AsyncMock(side_effect=error)
    tidal.get_track_by_external_id = AsyncMock(return_value=None)
    with pytest.raises(ResourceTemporarilyUnavailable) as excinfo:
        await _resolve_isrc(music)
    _assert_unreachable(excinfo.value, error, "Tidal")
    assert await _remembered(music) == kept

    spotify_track = create_track("spotify_1", "s9")
    spotify.get_track_by_external_id = _has(spotify_track)
    assert await _resolve_isrc(music) is spotify_track


@pytest.mark.parametrize("error", UNREACHABLE, ids=_error_id)
async def test_release_provider_that_could_not_be_reached_is_reported(
    music: MusicController, error: Exception
) -> None:
    """A release no provider has, while one of them could not be reached, is not a miss."""
    spotify, tidal = _album_provider("spotify_1"), _album_provider("tidal_1")
    spotify.get_album = AsyncMock(side_effect=error)
    _load(music, spotify, tidal, release=_release(urls=[SPOTIFY_ALBUM_URL]))

    # the linked album could not be fetched and the barcode finds nothing
    with pytest.raises(ResourceTemporarilyUnavailable) as excinfo:
        await _resolve_release(music)
    _assert_unreachable(excinfo.value, error, "Spotify")

    # the barcode could not be looked up
    spotify.get_album = AsyncMock(side_effect=MediaNotFoundError("gone"))
    spotify.get_album_by_external_id = AsyncMock(side_effect=error)
    with pytest.raises(ResourceTemporarilyUnavailable) as excinfo:
        await _resolve_release(music)
    _assert_unreachable(excinfo.value, error, "Spotify")

    tidal_album = create_album("tidal_1", TIDAL_ALBUM_ID)
    tidal.get_album_by_external_id = _has(tidal_album)
    tidal.get_album = AsyncMock(return_value=tidal_album)
    found = await _resolve_release(music)
    assert _found_on(found) == ("tidal_1", TIDAL_ALBUM_ID)


@pytest.mark.parametrize("error", [*UNREACHABLE, *SERVER_ERRORS], ids=_error_id)
@pytest.mark.parametrize("route", MUSICBRAINZ_ROUTES)
async def test_musicbrainz_that_could_not_be_reached_is_reported_by_name(
    music: MusicController, error: Exception, route: str
) -> None:
    """A MusicBrainz that could not be reached is reported by name, and no provider is asked."""
    spotify = _musicbrainz_failing_with(music, error, route)

    with pytest.raises(ResourceTemporarilyUnavailable) as excinfo:
        await _look_up_by_musicbrainz_id(music, route)

    _assert_unreachable(excinfo.value, error, "MusicBrainz")
    assert _requests(spotify) == 0


@pytest.mark.parametrize("route", MUSICBRAINZ_ROUTES)
async def test_musicbrainz_that_refused_the_request_is_not_reported_as_unreachable(
    music: MusicController, route: str
) -> None:
    """A client error of MusicBrainz is not taken for a MusicBrainz that could not answer."""
    error = aiohttp.ClientResponseError(MagicMock(), (), status=403)
    _musicbrainz_failing_with(music, error, route)

    with pytest.raises(aiohttp.ClientResponseError) as excinfo:
        await _look_up_by_musicbrainz_id(music, route)

    assert excinfo.value is error


# ---------------------------------------------------------------------------
# the form an external item was listed in
# ---------------------------------------------------------------------------


async def test_listed_form_of_an_external_item_is_kept(music: MusicController) -> None:
    """An external item is returned as it was listed, by its item id, with nothing looked up."""
    spotify = _track_provider("spotify_1")
    musicbrainz = _load(music, spotify, recording=_recording())
    listed = Track(
        item_id=RECORDING_ITEM_ID,
        provider=EXTERNAL_ID_PROVIDER,
        name="Listed Track",
        duration=123,
        external_ids={(ExternalID.MB_RECORDING, RECORDING_ID)},
        provider_mappings=set(),
    )
    assert await music.tracks.get_listed_external_item(RECORDING_ITEM_ID) is None

    await music.tracks.store_listed_external_item(listed)

    kept = await music.tracks.get_listed_external_item(RECORDING_ITEM_ID)
    assert isinstance(kept, Track)
    assert kept == listed
    assert (kept.name, kept.duration, kept.external_ids) == (
        "Listed Track",
        123,
        {(ExternalID.MB_RECORDING, RECORDING_ID)},
    )
    # the same id in another spelling names the same item
    spelled = f"{ExternalID.MB_RECORDING.value}:{RECORDING_ID.upper()}"
    assert await music.tracks.get_listed_external_item(spelled) == listed
    # another id, and the same id as another media type, were never listed
    assert (
        await music.tracks.get_listed_external_item(external_item_id(ExternalID.ISRC, ISRC)) is None
    )
    assert await music.albums.get_listed_external_item(RECORDING_ITEM_ID) is None
    musicbrainz.get_recording_details.assert_not_awaited()
    assert _requests(spotify) == 0


async def test_listed_form_is_only_kept_for_a_valid_external_item_id(
    music: MusicController,
) -> None:
    """An item id that names no external id is refused, to keep and to return."""
    _load(music)
    track = create_track("spotify_1", SPOTIFY_TRACK_ID)

    with pytest.raises(InvalidProviderID):
        await music.tracks.store_listed_external_item(track)
    with pytest.raises(InvalidProviderID):
        await music.tracks.get_listed_external_item("isrc:not-an-isrc")
