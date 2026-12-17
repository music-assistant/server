"""Tests for the iHeartRadio session, library sync and artist radio."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from music_assistant_models.enums import MediaType, ProviderFeature, StreamType
from music_assistant_models.errors import (
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    UnplayableMediaError,
)
from music_assistant_models.media_items import Podcast, Radio

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME
from music_assistant.providers.iheartradio.api import IHeartRadioApiClient
from music_assistant.providers.iheartradio.auth import IHeartRadioAuthManager, IHeartRadioSession
from music_assistant.providers.iheartradio.constants import (
    BATCH_URL_TTL,
    CONF_PROFILE_ID,
    CONF_SESSION_ID,
    CONF_SESSION_USERNAME,
    PATH_ARTIST_STATION,
    PATH_CATALOG_TRACK,
    PATH_FOLLOWS_ARTIST,
    PATH_FOLLOWS_ARTIST_ITEM,
    PATH_FOLLOWS_LIVE,
    PATH_FOLLOWS_LIVE_ITEM,
    PATH_GUEST_LOGIN,
    PATH_LIVE_STATION,
    PATH_LOGIN,
    PATH_PLAYBACK_REPORTING,
    PATH_PLAYBACK_STREAMS,
    PATH_PODCAST,
    PATH_PODCAST_EPISODE,
    PATH_PODCAST_EPISODE_METADATA,
    PATH_PODCAST_EPISODE_PROGRESS,
    PATH_PODCAST_EPISODES,
    PATH_PODCAST_FOLLOW_ITEM,
    PATH_PODCAST_FOLLOWS,
    PATH_RECS_ARTISTS,
    PATH_RECS_LIVE,
    PATH_SEARCH,
    PATH_SESSION,
    REC_ARTIST_RADIO,
    REC_LIVE_RADIO,
)
from music_assistant.providers.iheartradio.provider import IHeartRadioProvider

from .conftest import (
    ARTIST_STATION,
    EPISODE,
    INSTANCE_ID,
    PODCAST,
    PROFILE_ID,
    RADIO_ITEM,
    SESSION_ID,
    STATION,
    FakeApi,
)

STATION_ID = str(STATION["id"])
TRACK_ID = str(RADIO_ITEM["content"]["id"])
ARTIST_RADIO_ID = "artist:1805"
PODCAST_ID = str(PODCAST["id"])
EPISODE_ID = str(EPISODE["id"])
EPISODE_ITEM_ID = f"{PODCAST_ID}:{EPISODE_ID}"
EPISODE_METADATA_PATH = PATH_PODCAST_EPISODE_METADATA.format(podcast_id=PODCAST_ID)
EPISODE_PROGRESS_PATH = PATH_PODCAST_EPISODE_PROGRESS.format(
    podcast_id=PODCAST_ID, episode_id=EPISODE_ID
)


def _auth(provider: IHeartRadioProvider) -> IHeartRadioAuthManager:
    """Return the provider's auth manager."""
    assert provider.auth is not None
    return provider.auth


def _configure(provider: IHeartRadioProvider, **setup: str) -> None:
    """Give the provider setup values, credentials and stored session alike, and no session yet."""
    provider.get_setup_value = Mock(side_effect=setup.get)  # type: ignore[method-assign]
    _auth(provider).session = None


def _sign_in(provider: IHeartRadioProvider) -> None:
    """Give the provider the session of a signed-in account."""
    _auth(provider).session = IHeartRadioSession(PROFILE_ID, SESSION_ID, "user@example.com")


def _serve_http(
    provider: IHeartRadioProvider, *responses: tuple[int, bytes]
) -> list[dict[str, Any]]:
    """
    Answer the provider's real API requests with the given status and body, in order.

    Returns the keyword arguments of each HTTP request, filled in as they are made.

    :param provider: The provider whose API client should send real requests.
    :param responses: The status and body to answer each request with.
    """
    sent: list[dict[str, Any]] = []
    queue = list(responses)

    @asynccontextmanager
    async def fake_request(_method: str, _url: str, **kwargs: Any) -> AsyncIterator[Mock]:
        sent.append(kwargs)
        status, body = queue.pop(0)
        yield Mock(status=status, headers={}, read=AsyncMock(return_value=body))

    provider.mass = Mock(http_session=Mock(request=fake_request))
    provider.api.request = IHeartRadioApiClient.request.__get__(provider.api)  # type: ignore[method-assign]
    return sent


async def _reports(api: FakeApi) -> list[dict[str, Any]]:
    """Return the play reports sent so far, once the background tasks have run."""
    await asyncio.sleep(0)
    return [
        body
        for _, path, body in api.requests
        if path == PATH_PLAYBACK_REPORTING and isinstance(body, dict)
    ]


async def test_guest_session_without_credentials(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """Without credentials a guest session is opened, persisted, and adds no library features."""
    _configure(provider)
    api.responses[("POST", PATH_GUEST_LOGIN)] = {"profileId": 1, "sessionId": "guest-session"}
    persist = Mock()
    provider._update_setup_data = persist  # type: ignore[method-assign]
    await _auth(provider).login()
    assert _auth(provider).session == IHeartRadioSession("1", "guest-session", "")
    _, _, body = api.requests[-1]
    assert body is not None
    assert body["accessTokenType"] == "anon"
    persisted = {call.args[0]: call.args[1] for call in persist.call_args_list}
    assert persisted == {
        CONF_PROFILE_ID: "1",
        CONF_SESSION_ID: "guest-session",
        CONF_SESSION_USERNAME: "",
    }
    assert ProviderFeature.LIBRARY_RADIOS not in provider.supported_features
    assert ProviderFeature.RECOMMENDATIONS not in provider.supported_features


async def test_stored_session_is_reused(provider: IHeartRadioProvider, api: FakeApi) -> None:
    """A persisted session that the API still accepts skips the login."""
    _configure(
        provider,
        **{
            CONF_USERNAME: "gav@example.com",
            CONF_PASSWORD: "secret",
            CONF_PROFILE_ID: PROFILE_ID,
            CONF_SESSION_ID: SESSION_ID,
            CONF_SESSION_USERNAME: "gav@example.com",
        },
    )
    await _auth(provider).login()
    assert [(method, path) for method, path, _ in api.requests] == [("HEAD", PATH_SESSION)]
    assert _auth(provider).is_account
    assert ProviderFeature.LIBRARY_PODCASTS_EDIT in provider.supported_features
    assert ProviderFeature.RECOMMENDATIONS in provider.supported_features


async def test_account_login_when_stored_session_is_stale(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """A stored session of another account is dropped and the credentials are used."""
    _configure(
        provider,
        **{
            CONF_USERNAME: "gav@example.com",
            CONF_PASSWORD: "secret",
            CONF_PROFILE_ID: "9",
            CONF_SESSION_ID: "old",
            CONF_SESSION_USERNAME: "",
        },
    )
    api.responses[("POST", PATH_LOGIN)] = {"profileId": PROFILE_ID, "sessionId": SESSION_ID}
    await _auth(provider).login()
    method, path, body = api.requests[-1]
    assert (method, path) == ("POST", PATH_LOGIN)
    assert body is not None
    assert body["userName"] == "gav@example.com"
    assert body["host"] == "webapp.AU"
    assert _auth(provider).session == IHeartRadioSession(PROFILE_ID, SESSION_ID, "gav@example.com")


async def test_library_radios(provider: IHeartRadioProvider, api: FakeApi) -> None:
    """Followed live stations come first, then followed artists as artist radios."""
    api.responses[PATH_FOLLOWS_LIVE] = {"data": [{"liveStationId": STATION["id"]}]}
    api.responses[PATH_LIVE_STATION.format(station_id=STATION_ID)] = {"hits": [STATION]}
    api.responses[PATH_FOLLOWS_ARTIST] = {
        "data": [{"stationId": ARTIST_STATION["id"], "artistSeed": 1805, "artistName": "Tom Petty"}]
    }
    radios = [radio async for radio in provider.get_library_radios()]
    assert [(radio.item_id, radio.name, radio.is_dynamic) for radio in radios] == [
        (STATION_ID, "KIIS 1065", False),
        (ARTIST_RADIO_ID, "Tom Petty Radio", True),
    ]
    # an empty follow list is a 404
    api.responses[PATH_FOLLOWS_LIVE] = MediaNotFoundError("not found")
    api.responses[PATH_FOLLOWS_ARTIST] = MediaNotFoundError("not found")
    assert [radio async for radio in provider.get_library_radios()] == []


async def test_library_podcasts_follow_the_cursor(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """Followed podcasts are read page by page and parsed from the follow entries themselves."""
    api.pages[PATH_PODCAST_FOLLOWS] = [
        {"data": [PODCAST], "links": {"next": "cursor-2"}},
        {"data": [{**PODCAST, "id": 2, "title": "Second"}], "links": {}},
    ]
    podcasts = [podcast async for podcast in provider.get_library_podcasts()]
    assert [podcast.name for podcast in podcasts] == [PODCAST["title"], "Second"]
    assert api.calls[-1][1]["pageKey"] == "cursor-2"


@pytest.mark.parametrize("page", [{}, {"data": {}}])
async def test_library_podcasts_reject_a_broken_page(
    provider: IHeartRadioProvider, api: FakeApi, page: dict[str, Any]
) -> None:
    """A follow page without a list of entries raises instead of passing as an empty list."""
    api.responses[PATH_PODCAST_FOLLOWS] = page
    with pytest.raises(InvalidDataError):
        [podcast async for podcast in provider.get_library_podcasts()]


async def test_library_podcasts_empty_without_body(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """An empty follow list answered without a body yields no podcasts."""
    api.responses[PATH_PODCAST_FOLLOWS] = None
    assert [podcast async for podcast in provider.get_library_podcasts()] == []


async def test_library_add_and_remove_routes(provider: IHeartRadioProvider, api: FakeApi) -> None:
    """Following and unfollowing hit the endpoint of the item's kind with numeric ids."""
    live = Radio(item_id=STATION_ID, provider=INSTANCE_ID, name="KIIS", provider_mappings=set())
    artist = Radio(
        item_id=ARTIST_RADIO_ID,
        provider=INSTANCE_ID,
        name="Tom Petty Radio",
        provider_mappings=set(),
    )
    podcast = Podcast(
        item_id="21124503", provider=INSTANCE_ID, name="History", provider_mappings=set()
    )
    for item in (live, artist, podcast):
        assert await provider.library_add(item)
        assert await provider.library_remove(item.item_id, item.media_type)
    assert api.requests == [
        ("PUT", PATH_FOLLOWS_LIVE, {"liveStationId": 6185}),
        ("DELETE", PATH_FOLLOWS_LIVE_ITEM.format(station_id=STATION_ID), None),
        ("PUT", PATH_FOLLOWS_ARTIST, {"artistId": 1805}),
        ("DELETE", PATH_FOLLOWS_ARTIST_ITEM.format(artist_id="1805"), None),
        ("PUT", PATH_PODCAST_FOLLOW_ITEM.format(podcast_id="21124503"), None),
        ("DELETE", PATH_PODCAST_FOLLOW_ITEM.format(podcast_id="21124503"), None),
    ]


async def test_artist_radio_batches_and_track_stream(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """A batch registers the station once, retains its tracks and streams them with a report."""
    station_path = PATH_ARTIST_STATION.format(profile_id=PROFILE_ID, artist_id="1805")
    api.responses[("POST", station_path)] = ARTIST_STATION
    api.responses[("POST", PATH_PLAYBACK_STREAMS)] = {"items": [RADIO_ITEM]}
    api.responses[("POST", PATH_PLAYBACK_REPORTING)] = {
        "hourSkipsRemaining": 6,
        "daySkipsRemaining": 14,
    }
    tracks = await provider.get_dynamic_radio_tracks(ARTIST_RADIO_ID)
    assert [(track.item_id, track.name, track.artist_str) for track in tracks] == [
        (TRACK_ID, "I Won't Back Down", "Tom Petty")
    ]
    assert tracks[0].album is not None
    assert tracks[0].album.name == "Full Moon Fever"
    # the audio url is not on the track
    assert "custom-hls" not in str(tracks[0].to_dict())
    await provider.get_dynamic_radio_tracks(ARTIST_RADIO_ID)
    assert [path for _, path, _ in api.requests].count(station_path) == 1
    batch_request = next(body for _, path, body in api.requests if path == PATH_PLAYBACK_STREAMS)
    assert batch_request is not None
    assert batch_request["stationId"] == ARTIST_STATION["id"]

    details = await provider.get_stream_details(TRACK_ID, MediaType.TRACK)
    assert details.stream_type == StreamType.HLS
    assert details.path == RADIO_ITEM["streamUrl"]
    assert details.duration == 176
    assert 0 < details.expiration <= BATCH_URL_TTL
    # resolving the stream is not a play: the queue preloads the next track's details
    assert await _reports(api) == []
    # the start is reported once the track is heard, and only once per batch
    await provider.on_played(MediaType.TRACK, TRACK_ID, False, 5, tracks[0], is_playing=True)
    await provider.on_played(MediaType.TRACK, TRACK_ID, False, 35, tracks[0], is_playing=True)
    reports = await _reports(api)
    assert [(report["status"], report["secondsPlayed"]) for report in reports] == [("START", 0)]
    assert reports[0]["reportPayload"] == "opaque-report-token"
    assert reports[0]["stationId"] == ARTIST_STATION["id"]
    # a retained track resolves without the catalog
    assert (await provider.get_track(TRACK_ID)).name == "I Won't Back Down"


async def test_catalog_listing_stays_unplayable(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """An album's listing of a song stays unplayable while an artist radio serves that song."""
    station = provider.stations.register("1805", ARTIST_STATION["id"], now=time.time())
    station.add_batch({TRACK_ID: RADIO_ITEM}, now=time.time())
    api.responses[PATH_CATALOG_TRACK.format(track_id=TRACK_ID)] = {
        "tracks": [{"id": int(TRACK_ID), "title": "I Won't Back Down"}]
    }
    listing = await provider.get_track(f"catalog:{TRACK_ID}")
    assert listing.item_id == f"catalog:{TRACK_ID}"
    assert not listing.available
    assert (await provider.get_track(TRACK_ID)).available
    with pytest.raises(UnplayableMediaError):
        await provider.get_stream_details(f"catalog:{TRACK_ID}", MediaType.TRACK)


async def test_expired_batch_is_refused(provider: IHeartRadioProvider, api: FakeApi) -> None:
    """A track whose batch has outlived its audio urls is refused instead of handed to ffmpeg."""
    station = provider.stations.register("1805", ARTIST_STATION["id"], now=0)
    station.add_batch({TRACK_ID: RADIO_ITEM}, now=0)
    with pytest.raises(MediaNotFoundError):
        await provider.get_stream_details(TRACK_ID, MediaType.TRACK)
    assert await _reports(api) == []


async def test_on_played_reports_done_or_skip(provider: IHeartRadioProvider, api: FakeApi) -> None:
    """A finished track is reported as DONE, a stopped one as SKIP once another track starts."""
    next_track_id = "607289"
    station = provider.stations.register("1805", ARTIST_STATION["id"], now=1e12)
    station.add_batch({TRACK_ID: RADIO_ITEM, next_track_id: RADIO_ITEM}, now=1e12)
    api.responses[("POST", PATH_PLAYBACK_REPORTING)] = {}
    track = Mock()
    await provider.on_played(MediaType.TRACK, TRACK_ID, True, 176, track)
    await provider.on_played(MediaType.TRACK, TRACK_ID, False, 40, track)
    # a stop could still be a pause, so nothing is reported until another track starts
    assert [report["status"] for report in await _reports(api)] == ["DONE"]
    await provider.on_played(MediaType.TRACK, next_track_id, False, 5, track, is_playing=True)
    # "mark as unplayed" is not a play
    await provider.on_played(MediaType.TRACK, TRACK_ID, False, 0, track)
    reports = await _reports(api)
    assert [(report["status"], report["secondsPlayed"]) for report in reports] == [
        ("DONE", 176),
        ("SKIP", 40),
        ("START", 0),
    ]


async def test_on_played_pause_is_not_a_skip(provider: IHeartRadioProvider, api: FakeApi) -> None:
    """A track paused and resumed is reported once as started and once as done."""
    station = provider.stations.register("1805", ARTIST_STATION["id"], now=1e12)
    station.add_batch({TRACK_ID: RADIO_ITEM}, now=1e12)
    api.responses[("POST", PATH_PLAYBACK_REPORTING)] = {}
    track = Mock()
    await provider.on_played(MediaType.TRACK, TRACK_ID, False, 30, track, is_playing=True)
    # paused, then resumed
    await provider.on_played(MediaType.TRACK, TRACK_ID, False, 60, track)
    await provider.on_played(MediaType.TRACK, TRACK_ID, False, 90, track, is_playing=True)
    await provider.on_played(MediaType.TRACK, TRACK_ID, True, 176, track)
    reports = await _reports(api)
    assert [(report["status"], report["secondsPlayed"]) for report in reports] == [
        ("START", 0),
        ("DONE", 176),
    ]


async def test_search_offers_artists_as_artist_radio(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """An artist hit becomes its artist radio, listed after the live stations."""
    api.responses[PATH_SEARCH] = {
        "results": {
            "stations": [{"id": 1, "name": "Tom FM"}],
            "artists": [{"id": 1805, "name": "Tom Petty", "image": "https://i.iheart.com/x.jpg"}],
        }
    }
    results = await provider.search("tom", [MediaType.RADIO])
    assert [(radio.item_id, radio.name) for radio in results.radio] == [
        ("1", "Tom FM"),
        (ARTIST_RADIO_ID, "Tom Petty Radio"),
    ]
    assert api.calls[-1][1]["artist"] == "true"


@pytest.mark.parametrize(
    ("status", "body"),
    [(401, b""), (400, b'{"errors": [{"code": 2, "description": "Session expired"}]}')],
)
async def test_rejected_session_is_renewed_once(
    provider: IHeartRadioProvider, status: int, body: bytes
) -> None:
    """A request the API answers with a rejected session is retried once with a fresh session."""
    sent = _serve_http(provider, (status, body), (200, b'{"ok": true}'))

    async def relogin(stale: IHeartRadioSession | None = None) -> None:
        assert stale is _auth(provider).session
        _auth(provider).session = IHeartRadioSession("2", "fresh", "")

    _auth(provider).relogin = relogin  # type: ignore[method-assign]
    assert await provider.api.request("GET", "/api/v3/anything") == {"ok": True}
    assert [kwargs["headers"]["X-IHR-Session-ID"] for kwargs in sent] == [SESSION_ID, "fresh"]


async def test_rejected_login_is_login_failed(provider: IHeartRadioProvider) -> None:
    """A 400 on a login request raises LoginFailed with the API's own reason."""
    _serve_http(provider, (400, b'{"errors": [{"code": 1, "description": "Bad password"}]}'))
    with pytest.raises(LoginFailed, match="Bad password"):
        await provider.api.request("POST", PATH_LOGIN, authenticated=False)


@pytest.mark.parametrize(
    ("status", "body"),
    [(400, b'{"error": {"code": 404, "description": "Episode not found"}}'), (404, b"")],
)
async def test_missing_content_is_not_found(
    provider: IHeartRadioProvider, status: int, body: bytes
) -> None:
    """A 400 or 404 that is not about the session raises MediaNotFoundError without a relogin."""
    sent = _serve_http(provider, (status, body))
    relogin = AsyncMock()
    _auth(provider).relogin = relogin  # type: ignore[method-assign]
    with pytest.raises(MediaNotFoundError):
        await provider.api.request("GET", "/api/v3/podcast/episodes/1")
    assert len(sent) == 1
    relogin.assert_not_called()


def test_rate_limit_carries_retry_after(provider: IHeartRadioProvider) -> None:
    """A 429 raises RateLimited with the server's Retry-After as the backoff."""
    response = Mock(status=429, headers={"Retry-After": "7"})
    with pytest.raises(RateLimited) as err:
        provider.api._handle_response("https://au.api.iheart.com/x", response, b"")
    assert err.value.backoff_time == 7


@pytest.mark.parametrize(
    ("progress", "expected"),
    [
        pytest.param(
            [{"episodeId": int(EPISODE_ID), "secondsPlayed": 123, "completed": False}],
            (False, 123000, None),
            id="in_progress",
        ),
        pytest.param(
            [{"episodeId": int(EPISODE_ID), "secondsPlayed": 1862, "completed": True}],
            (True, 1862000, None),
            id="completed",
        ),
        pytest.param(
            [{"episodeId": 1, "secondsPlayed": 50, "completed": False}],
            (False, 0, None),
            id="other_episode_only",
        ),
        pytest.param([], (False, 0, None), id="no_progress"),
    ],
)
async def test_resume_position_comes_from_the_account(
    provider: IHeartRadioProvider,
    api: FakeApi,
    progress: list[dict[str, Any]],
    expected: tuple[bool, int, None],
) -> None:
    """The resume point of an episode is what the account holds for it, in milliseconds."""
    _sign_in(provider)
    api.responses[EPISODE_METADATA_PATH] = {"newEpisodes": [], "progress": progress}
    result = await provider.get_resume_position(EPISODE_ITEM_ID, MediaType.PODCAST_EPISODE)
    assert result == expected


async def test_episode_listing_carries_the_account_progress(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """Listed episodes show what the account finished or part played."""
    _sign_in(provider)
    api.responses[PATH_PODCAST.format(podcast_id=PODCAST_ID)] = PODCAST
    api.pages[PATH_PODCAST_EPISODES.format(podcast_id=PODCAST_ID)] = [
        {"data": [{**EPISODE, "id": episode_id} for episode_id in (3, 2, 1)], "links": {}}
    ]
    api.responses[EPISODE_METADATA_PATH] = {
        "progress": [
            {"episodeId": 3, "secondsPlayed": 1862, "completed": True},
            {"episodeId": 2, "secondsPlayed": 123, "completed": False},
        ]
    }
    episodes = [episode async for episode in provider.get_podcast_episodes(PODCAST_ID)]
    assert [(episode.fully_played, episode.resume_position_ms) for episode in episodes] == [
        (True, 1862000),
        (False, 123000),
        (None, None),
    ]


async def test_single_episode_carries_the_account_progress(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """A single episode shows what the account part played, like the listing does."""
    _sign_in(provider)
    api.responses[PATH_PODCAST.format(podcast_id=PODCAST_ID)] = PODCAST
    api.responses[PATH_PODCAST_EPISODE.format(episode_id=EPISODE_ID)] = {"episode": EPISODE}
    api.pages[PATH_PODCAST_EPISODES.format(podcast_id=PODCAST_ID)] = [
        {"data": [EPISODE], "links": {}}
    ]
    api.responses[EPISODE_METADATA_PATH] = {
        "progress": [{"episodeId": int(EPISODE_ID), "secondsPlayed": 123, "completed": False}]
    }
    episode = await provider.get_podcast_episode(EPISODE_ITEM_ID)
    assert (episode.fully_played, episode.resume_position_ms) == (False, 123000)


async def test_resume_position_survives_an_api_failure(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """A failed progress request leaves the resume point to Music Assistant instead of failing."""
    _sign_in(provider)
    api.responses[EPISODE_METADATA_PATH] = ResourceTemporarilyUnavailable("down")
    with pytest.raises(NotImplementedError):
        await provider.get_resume_position(EPISODE_ITEM_ID, MediaType.PODCAST_EPISODE)


async def test_resume_position_is_not_offered_without_an_account(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """A guest session has no progress, so nothing is asked and Music Assistant uses its own."""
    with pytest.raises(NotImplementedError):
        await provider.get_resume_position(EPISODE_ITEM_ID, MediaType.PODCAST_EPISODE)
    _sign_in(provider)
    with pytest.raises(NotImplementedError):
        await provider.get_resume_position(STATION_ID, MediaType.RADIO)
    assert api.requests == []


@pytest.mark.parametrize(
    ("fully_played", "position", "is_playing", "expected"),
    [
        pytest.param(False, 640, False, {"secondsPlayed": 640, "completed": False}, id="stopped"),
        pytest.param(True, 1862, False, {"secondsPlayed": 1862, "completed": True}, id="done"),
        pytest.param(False, 0, False, {"secondsPlayed": 0, "completed": False}, id="unplayed"),
    ],
)
async def test_on_played_saves_episode_progress(
    provider: IHeartRadioProvider,
    api: FakeApi,
    *,
    fully_played: bool,
    position: int,
    is_playing: bool,
    expected: dict[str, Any],
) -> None:
    """The progress of an episode is saved to the account, also when it is marked as unplayed."""
    _sign_in(provider)
    await provider.on_played(
        MediaType.PODCAST_EPISODE,
        EPISODE_ITEM_ID,
        fully_played,
        position,
        Mock(),
        is_playing=is_playing,
    )
    assert api.requests == [("PUT", EPISODE_PROGRESS_PATH, expected)]


async def test_on_played_saves_no_episode_progress_while_playing(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """Progress reports while an episode plays are not sent, only the one when it stops."""
    _sign_in(provider)
    await provider.on_played(
        MediaType.PODCAST_EPISODE, EPISODE_ITEM_ID, False, 300, Mock(), is_playing=True
    )
    assert api.requests == []


async def test_on_played_saves_no_episode_progress_without_an_account(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """A guest session has nowhere to save the progress of an episode."""
    await provider.on_played(MediaType.PODCAST_EPISODE, EPISODE_ITEM_ID, False, 300, Mock())
    assert api.requests == []


async def test_progress_is_reused_until_it_is_saved(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """Back to back lookups share one progress request, and saving progress asks again."""
    stored: dict[str, Any] = {}

    async def get_with_freshness(key: str, **_kwargs: Any) -> tuple[Any, bool, bool]:
        return (stored[key], True, True) if key in stored else (None, False, False)

    async def store(key: str, data: Any, **_kwargs: Any) -> None:
        stored[key] = data

    async def drop(key: str, **_kwargs: Any) -> None:
        stored.pop(key, None)

    _sign_in(provider)
    api.responses[EPISODE_METADATA_PATH] = {"progress": []}
    cache = provider.mass.cache
    with (
        patch.object(cache, "get_with_freshness", get_with_freshness),
        patch.object(cache, "set", store),
        patch.object(cache, "delete", drop),
    ):
        await provider.get_resume_position(EPISODE_ITEM_ID, MediaType.PODCAST_EPISODE)
        await provider.get_resume_position(EPISODE_ITEM_ID, MediaType.PODCAST_EPISODE)
        assert [path for path, _ in api.calls] == [EPISODE_METADATA_PATH]
        await provider.on_played(MediaType.PODCAST_EPISODE, EPISODE_ITEM_ID, False, 0, Mock())
        await provider.get_resume_position(EPISODE_ITEM_ID, MediaType.PODCAST_EPISODE)
        assert [path for path, _ in api.calls] == [EPISODE_METADATA_PATH] * 2


async def test_recommendation_rows_hold_the_account_recommendations(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """The rows list the recommended artist radios and live stations, skipping broken entries."""
    api.responses[PATH_RECS_ARTISTS] = {
        "tiles": [{"item": {"id": 83301, "artistName": "AC/DC"}}, {"item": "broken"}, {}]
    }
    api.responses[PATH_RECS_LIVE] = {"tiles": [{"item": STATION}]}
    rows = await provider.get_recommendations()
    assert [row.item_id for row in rows] == [REC_ARTIST_RADIO, REC_LIVE_RADIO]
    assert all(row.enabled_by_default for row in rows)
    artists = await provider.get_recommendation_items(REC_ARTIST_RADIO)
    assert [(item.item_id, item.name) for item in artists] == [("artist:83301", "AC/DC Radio")]
    stations = await provider.get_recommendation_items(REC_LIVE_RADIO)
    assert [item.item_id for item in stations] == [STATION_ID]
    assert await provider.get_recommendation_items("unknown") == []


async def test_broken_recommendation_list_is_not_passed_as_empty(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """A recommendation answer without its list raises, so it is not cached as an empty row."""
    api.responses[PATH_RECS_LIVE] = {"error": "unexpected"}
    with pytest.raises(InvalidDataError):
        await provider.get_recommendation_items(REC_LIVE_RADIO)
