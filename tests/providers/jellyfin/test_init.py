"""Tests for the Jellyfin provider."""

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest import mock

import aiofiles
import pytest
from aiohttp import ClientConnectionError, ClientResponseError, ClientSession
from aiojellyfin import Connection
from aiojellyfin.session import NotFound as SessionNotFound
from aiojellyfin.session import Session, SessionConfiguration
from aiojellyfin.testing import FixtureBuilder
from aiojellyfin.testing import Session as FixtureSession
from music_assistant_models.enums import MediaType, ProviderFeature
from music_assistant_models.errors import LoginFailed, ProviderUnavailableError

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME
from music_assistant.mass import MusicAssistant
from music_assistant.models.setup_flow import SetupFlowContext, SetupSession
from music_assistant.providers.jellyfin import (
    CONF_ACCESS_TOKEN,
    CONF_USER_ID,
    JellyfinProvider,
    authenticate_with_quick_connect,
    initiate_quick_connect,
    setup_flow,
)
from tests.common import get_fixtures_dir, wait_for_sync_completion

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.media_items import Track
    from music_assistant_models.streamdetails import StreamDetails

TRACK_FIXTURE = Path(__file__).parent / "fixtures" / "tracks" / "do_i_wanna_know.json"
TRACK_ID = "da9c458e425584680765ddc3a89cbc0c"
SERVER_INFO = {"ProductName": "Jellyfin Server", "Version": "10.11.11"}


@pytest.fixture
async def jellyfin_provider(mass: MusicAssistant) -> AsyncGenerator[ProviderConfig]:
    """Configure an aiojellyfin test fixture, and add a provider to mass that uses it."""
    f = FixtureBuilder()
    async for _, artist in get_fixtures_dir("artists", "jellyfin"):
        f.add_json_bytes(artist)

    async for _, album in get_fixtures_dir("albums", "jellyfin"):
        f.add_json_bytes(album)

    async for _, track in get_fixtures_dir("tracks", "jellyfin"):
        f.add_json_bytes(track)

    async with _setup_provider(mass, f) as config:
        yield config


@pytest.mark.usefixtures("jellyfin_provider")
async def test_get_artist_albums(mass: MusicAssistant) -> None:
    """Test that get_artist_albums returns albums for a real artist ID."""
    artists = await mass.music.artists.library_items(search="Ash", summary=False)
    ash = artists[0]
    prov_mapping = next(m for m in ash.provider_mappings if m.provider_domain == "jellyfin")
    albums = await mass.music.artists.get_provider_artist_albums(
        prov_mapping.item_id, prov_mapping.provider_instance
    )
    assert any(album.name == "Nu-Clear Sounds" for album in albums.items)


@pytest.mark.usefixtures("jellyfin_provider")
async def test_initial_sync(mass: MusicAssistant) -> None:
    """Test that initial sync worked."""
    artists = await mass.music.artists.library_items(search="Ash")
    assert artists[0].name == "Ash"

    albums = await mass.music.albums.library_items(search="christmas")
    assert albums[0].name == "This Is Christmas"

    tracks = await mass.music.tracks.library_items(search="where the bands are")
    assert tracks[0].name == "Where the Bands Are"
    assert tracks[0].version == "2018 Version"


async def test_quick_connect_authentication() -> None:
    """Test Jellyfin Quick Connect exchanges an approved secret for a token."""
    http_session = mock.MagicMock(spec=ClientSession)

    def response_context(payload: dict[str, object]) -> mock.MagicMock:
        response = mock.MagicMock()
        response.json = mock.AsyncMock(return_value=payload)
        context = mock.MagicMock()
        context.__aenter__ = mock.AsyncMock(return_value=response)
        context.__aexit__ = mock.AsyncMock(return_value=None)
        return context

    http_session.post.side_effect = [
        response_context({"Secret": "secret", "Code": "123456"}),
        response_context({"User": {"Id": "user-id"}, "AccessToken": "access-token"}),
    ]
    http_session.get.side_effect = [
        response_context({"Authenticated": False}),
        response_context({"Authenticated": True}),
    ]
    session_config = SessionConfiguration(
        session=cast("ClientSession", http_session),
        url="https://jellyfin.example",
        app_name="Music Assistant",
        app_version="1.0",
        device_name="test device",
        device_id="test-device-id",
    )

    secret, code = await initiate_quick_connect(session_config)
    with mock.patch("music_assistant.providers.jellyfin.asyncio.sleep", mock.AsyncMock()):
        client = await authenticate_with_quick_connect(session_config, secret)

    assert code == "123456"
    assert isinstance(client, Connection)
    assert client._user_id == "user-id"
    assert client._access_token == "access-token"
    assert http_session.get.call_count == 2
    assert http_session.post.call_args_list[1].kwargs["json"] == {"Secret": "secret"}


async def test_saved_token_is_verified_on_start() -> None:
    """Test a provider set up with Quick Connect checks its saved token when it starts."""
    provider = _token_provider()
    get_media_folders = mock.AsyncMock(return_value={"Items": []})

    with (
        mock.patch.object(Connection, "get_media_folders", get_media_folders),
        mock.patch.object(Session, "get_json", mock.AsyncMock(return_value=SERVER_INFO)),
    ):
        await provider.handle_async_init()

    get_media_folders.assert_awaited_once()
    assert provider._client._access_token == "saved-token"
    assert provider._client._user_id == "saved-user"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (lambda: _response_error(401), LoginFailed),
        (lambda: _response_error(403), LoginFailed),
        (lambda: _response_error(503), ProviderUnavailableError),
        (lambda: ClientConnectionError("connection refused"), ProviderUnavailableError),
        (TimeoutError, ProviderUnavailableError),
    ],
    ids=["unauthorized", "forbidden", "server-error", "connection-refused", "timeout"],
)
async def test_saved_token_check_failure(
    error: Callable[[], Exception], expected: type[Exception]
) -> None:
    """Test a rejected token asks for a new sign-in and an unreachable server is retried."""
    provider = _token_provider()

    with (
        mock.patch.object(Connection, "get_media_folders", mock.AsyncMock(side_effect=error())),
        pytest.raises(expected),
    ):
        await provider.handle_async_init()


async def test_password_sign_in_on_start() -> None:
    """Test a provider set up with a password signs in with it when it starts."""
    provider = _password_provider()
    client = mock.MagicMock()
    client._session.get_json = mock.AsyncMock(return_value=SERVER_INFO)
    authenticate = mock.AsyncMock(return_value=client)

    with mock.patch("music_assistant.providers.jellyfin.authenticate_by_name", authenticate):
        await provider.handle_async_init()

    authenticate.assert_awaited_once_with(mock.ANY, "username", "password")
    assert provider._client is client


@pytest.mark.parametrize(("version", "supported"), [("10.10.7", False), ("10.11.0", True)])
async def test_playlist_move_needs_jellyfin_10_11(version: str, supported: bool) -> None:
    """Test reordering is only offered on servers that place moved tracks correctly."""
    provider = _password_provider()
    client = mock.MagicMock()
    client._session.get_json = mock.AsyncMock(return_value={"Version": version})

    with mock.patch(
        "music_assistant.providers.jellyfin.authenticate_by_name",
        mock.AsyncMock(return_value=client),
    ):
        await provider.handle_async_init()

    assert (ProviderFeature.PLAYLIST_TRACKS_MOVE in provider.supported_features) is supported


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (lambda: _response_error(401), LoginFailed),
        (lambda: _response_error(403), LoginFailed),
        (lambda: _response_error(503), ProviderUnavailableError),
        (lambda: ClientConnectionError("connection refused"), ProviderUnavailableError),
        (TimeoutError, ProviderUnavailableError),
    ],
    ids=["unauthorized", "forbidden", "server-error", "connection-refused", "timeout"],
)
async def test_password_sign_in_failure(
    error: Callable[[], Exception], expected: type[Exception]
) -> None:
    """Test rejected credentials ask for a new sign-in and an unreachable server is retried."""
    provider = _password_provider()

    with (
        mock.patch(
            "music_assistant.providers.jellyfin.authenticate_by_name",
            mock.AsyncMock(side_effect=error()),
        ),
        pytest.raises(expected),
    ):
        await provider.handle_async_init()


async def test_password_setup_clears_quick_connect_credentials() -> None:
    """Switching to password authentication removes stale token credentials."""
    collected: dict[str, Any] = {}
    session = _setup_flow_session(
        {
            CONF_ACCESS_TOKEN: "old-token",
            CONF_USER_ID: "old-user",
        },
        [
            {"auth_method": "password"},
            {
                "url": "https://jellyfin.example",
                CONF_USERNAME: "user",
                CONF_PASSWORD: "password",
                "verify_ssl": True,
            },
        ],
        collected,
    )

    await setup_flow.run_setup(session)

    assert collected == {
        "url": "https://jellyfin.example",
        CONF_USERNAME: "user",
        CONF_PASSWORD: "password",
        "verify_ssl": True,
        CONF_ACCESS_TOKEN: None,
        CONF_USER_ID: None,
    }


async def test_quick_connect_setup_clears_password_credentials() -> None:
    """Quick Connect setup stores its token without stale password credentials."""
    collected: dict[str, Any] = {}
    session = _setup_flow_session(
        {
            CONF_USERNAME: "old-user",
            CONF_PASSWORD: "old-password",
        },
        [
            {"auth_method": "quick_connect"},
            {"url": "https://jellyfin.example", "verify_ssl": True},
        ],
        collected,
    )
    client = SimpleNamespace(_access_token="new-token", _user_id="new-user")
    captured: dict[str, Any] = {}

    async def external_until(awaitable: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return await awaitable

    with (
        mock.patch.object(session, "external_until", new=external_until),
        mock.patch.object(
            setup_flow,
            "initiate_quick_connect",
            new=mock.AsyncMock(return_value=("secret", "123456")),
        ),
        mock.patch.object(
            setup_flow,
            "authenticate_with_quick_connect",
            new=mock.AsyncMock(return_value=client),
        ),
    ):
        await setup_flow.run_setup(session)

    assert captured["copy_text"] == "123456"
    assert collected == {
        CONF_USERNAME: None,
        CONF_PASSWORD: None,
        "url": "https://jellyfin.example",
        "verify_ssl": True,
        CONF_ACCESS_TOKEN: "new-token",
        CONF_USER_ID: "new-user",
        "device_id": "server-id",
    }


async def test_get_stream_details_loudness(
    mass: MusicAssistant, jellyfin_provider: ProviderConfig
) -> None:
    """Test stream details carry and store loudness derived from Jellyfin's ReplayGain."""
    stream_details, set_track_loudness = await _get_stream_details_with_loudness(
        mass, jellyfin_provider, TRACK_ID
    )

    assert stream_details.loudness == pytest.approx(-9.6)
    assert stream_details.loudness_album is None
    set_track_loudness.assert_awaited_once_with(
        item_id=TRACK_ID,
        provider_instance_id_or_domain=jellyfin_provider.instance_id,
        loudness=stream_details.loudness,
        loudness_album=None,
    )


async def test_get_stream_details_album_loudness(mass: MusicAssistant) -> None:
    """Test album loudness from Jellyfin's AlbumNormalizationGain reaches stream details."""
    async with aiofiles.open(TRACK_FIXTURE, encoding="utf-8") as fp:
        track = json.loads(await fp.read())
    track["Id"] = "album-gain-track"
    track["AlbumNormalizationGain"] = -10.0
    fixture = FixtureBuilder()
    fixture.add_json_bytes(json.dumps(track))

    async with _setup_provider(mass, fixture) as config:
        stream_details, set_track_loudness = await _get_stream_details_with_loudness(
            mass, config, "album-gain-track"
        )

    assert stream_details.loudness == pytest.approx(-9.6)
    assert stream_details.loudness_album == pytest.approx(-8.0)
    set_track_loudness.assert_awaited_once_with(
        item_id="album-gain-track",
        provider_instance_id_or_domain=config.instance_id,
        loudness=stream_details.loudness,
        loudness_album=stream_details.loudness_album,
    )


async def test_get_track_lyrics(mass: MusicAssistant, jellyfin_provider: ProviderConfig) -> None:
    """Test get_track fills in plain and synced lyrics from Jellyfin's lyrics endpoint."""
    response = {
        "Lyrics": [
            {"Text": "Hello", "Start": 10_000_000},
            {"Text": "World", "Start": 25_000_000},
        ]
    }

    track = await _get_track_with_lyrics_response(mass, jellyfin_provider, response)

    assert track.metadata.lyrics == "Hello\nWorld"
    assert track.metadata.lrc_lyrics == "[00:01.00]Hello\n[00:02.50]World"


@pytest.mark.parametrize(
    ("error", "logged"),
    [
        (SessionNotFound("Resource not found"), False),
        (ClientResponseError(mock.MagicMock(), (), status=401), True),
        (ClientResponseError(mock.MagicMock(), (), status=503), True),
        (ClientConnectionError("connection refused"), True),
    ],
    ids=["no-lyrics", "unauthorized", "server-error", "connection-refused"],
)
async def test_get_track_lyrics_unavailable(
    mass: MusicAssistant, jellyfin_provider: ProviderConfig, error: Exception, logged: bool
) -> None:
    """Test a failing lyrics request never breaks get_track, and only real errors are logged."""
    provider = mass.get_provider(jellyfin_provider.instance_id)
    assert isinstance(provider, JellyfinProvider)

    with mock.patch.object(provider.logger, "debug") as debug:
        track = await _get_track_with_lyrics_response(mass, jellyfin_provider, error)

    assert track.item_id == TRACK_ID
    assert track.metadata.lyrics is None
    assert track.metadata.lrc_lyrics is None
    assert debug.called is logged


@pytest.mark.parametrize(
    ("error", "slug"),
    [
        (ClientResponseError(mock.MagicMock(), (), status=401), "quick_connect_disabled"),
        (TimeoutError(), "server_timeout"),
    ],
)
async def test_quick_connect_start_failure(error: Exception, slug: str) -> None:
    """A server that refuses or does not answer Quick Connect is named as such on the form."""
    session = _setup_flow_session(
        {},
        [
            {"auth_method": "quick_connect"},
            {"url": "https://jellyfin.example", "verify_ssl": True},
        ],
        {},
    )
    form = cast("mock.AsyncMock", session.form)

    with (
        mock.patch.object(
            setup_flow,
            "initiate_quick_connect",
            new=mock.AsyncMock(side_effect=error),
        ),
        # the flow asks for the form again, and the fake session has no third answer
        pytest.raises(StopAsyncIteration),
    ):
        await setup_flow.run_setup(session)

    assert form.await_args_list[-1].kwargs["errors"] == {"base": slug}


def _response_error(status: int) -> ClientResponseError:
    """Return the error aiohttp raises for an HTTP error status."""
    return ClientResponseError(mock.MagicMock(), (), status=status)


def _token_provider() -> JellyfinProvider:
    """Create a Jellyfin provider whose setup data holds a saved Quick Connect token."""
    setup_values = {
        "url": "https://jellyfin.example",
        "verify_ssl": True,
        CONF_ACCESS_TOKEN: "saved-token",
        CONF_USER_ID: "saved-user",
        "device_id": "saved-device",
    }
    mass = mock.MagicMock()
    mass.version = "1.0"
    manifest = mock.MagicMock(domain="jellyfin")
    config = mock.MagicMock()
    config.get_value.return_value = "GLOBAL"
    provider = JellyfinProvider(mass, manifest, config)
    provider.get_setup_value = setup_values.get  # type: ignore[method-assign,assignment]
    return provider


def _password_provider() -> JellyfinProvider:
    """Create a Jellyfin provider whose setup data holds a username and password."""
    setup_values = {
        "url": "https://jellyfin.example",
        "verify_ssl": True,
        CONF_USERNAME: "username",
        CONF_PASSWORD: "password",
        "device_id": "saved-device",
    }
    mass = mock.MagicMock()
    mass.version = "1.0"
    manifest = mock.MagicMock(domain="jellyfin")
    config = mock.MagicMock()
    config.get_value.return_value = "GLOBAL"
    provider = JellyfinProvider(mass, manifest, config)
    provider.get_setup_value = setup_values.get  # type: ignore[method-assign,assignment]
    return provider


def _setup_flow_session(
    setup_data: dict[str, Any], form_values: list[dict[str, Any]], collected: dict[str, Any]
) -> SetupSession:
    """Create a setup-flow session with deterministic form responses."""
    mass = mock.MagicMock()
    mass.server_id = "server-id"
    mass.version = "1.0"
    mass.http_session = mock.MagicMock()
    mass.http_session_no_ssl = mock.MagicMock()
    form = mock.AsyncMock(side_effect=form_values)

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"instance_id": "jellyfin--1"}

    session = SetupSession(
        mass,
        "flow-test",
        SetupFlowContext(kind="setup", reason="user", domain="jellyfin", setup_data=setup_data),
        finish,
    )
    session.form = form  # type: ignore[method-assign]
    return session


@asynccontextmanager
async def _setup_provider(
    mass: MusicAssistant, fixture: FixtureBuilder
) -> AsyncIterator[ProviderConfig]:
    """Add a Jellyfin provider backed by the given aiojellyfin fixture and sync it."""
    original_get_json = FixtureSession.get_json

    async def get_json(session: FixtureSession, url: str, params: Mapping[str, str]) -> Any:
        if url == "/System/Info/Public":
            return SERVER_INFO
        return await original_get_json(session, url, params)

    with (
        mock.patch(
            "music_assistant.providers.jellyfin.authenticate_by_name",
            fixture.to_authenticate_by_name(),
        ),
        mock.patch.object(FixtureSession, "get_json", get_json),
    ):
        async with wait_for_sync_completion(mass):
            config = await mass.config._create_provider_instance(
                "jellyfin",
                {},
                # connection details are collected by the setup flow and live in setup_data
                setup_data=mass.config._encrypt_values(
                    {
                        "url": "http://localhost",
                        "username": "username",
                        "password": "password",
                    }
                ),
            )
            await mass.music.start_sync()

        yield config


async def _get_track_with_lyrics_response(
    mass: MusicAssistant, config: ProviderConfig, response: dict[str, Any] | Exception
) -> Track:
    """Get a track while Jellyfin's lyrics endpoint returns the given response or raises it."""
    provider = mass.get_provider(config.instance_id)
    assert isinstance(provider, JellyfinProvider)
    session = provider._client._session
    original_get_json = session.get_json

    async def get_json(url: str, params: Mapping[str, str]) -> dict[str, Any]:
        if url.endswith("/Lyrics"):
            if isinstance(response, Exception):
                raise response
            return response
        return await original_get_json(url, params)

    with mock.patch.object(session, "get_json", get_json):
        return await provider.get_track(TRACK_ID)


async def _get_stream_details_with_loudness(
    mass: MusicAssistant, config: ProviderConfig, item_id: str
) -> tuple[StreamDetails, mock.AsyncMock]:
    """Get stream details and await the loudness store task, returning its mock."""
    provider = mass.get_provider(config.instance_id)
    assert isinstance(provider, JellyfinProvider)
    set_track_loudness = mock.AsyncMock()
    tasks: list[asyncio.Task[Any]] = []

    def _create_task(target: Coroutine[Any, Any, Any], *_args: Any, **_kwargs: Any) -> None:
        tasks.append(asyncio.create_task(target))

    with (
        mock.patch.object(mass.streams.audio_analysis, "set_track_loudness", set_track_loudness),
        mock.patch.object(mass, "create_task", _create_task),
    ):
        stream_details = await provider.get_stream_details(item_id, MediaType.TRACK)
        await asyncio.gather(*tasks)
    return stream_details, set_track_loudness
