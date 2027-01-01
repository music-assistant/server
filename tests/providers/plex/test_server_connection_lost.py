"""Tests for a Plex provider whose server stops answering."""

from __future__ import annotations

import asyncio
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import ProviderUnavailableError, SetupFailedError
from music_assistant_models.media_items import AudioFormat, ProviderMapping, Track
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.plex import PlexProvider
from music_assistant.providers.plex.constants import (
    AUTH_TOKEN_UNAUTH,
    CONF_AUTH_TOKEN,
    CONF_LIBRARY_ID,
    CONF_LOCAL_SERVER_IP,
    CONF_LOCAL_SERVER_PORT,
    CONF_LOCAL_SERVER_SSL,
    CONF_LOCAL_SERVER_VERIFY_CERT,
)
from music_assistant.providers.plex.helpers import CONF_LIBRARY_TYPE, SUPPORTED_FEATURES

INSTANCE_ID = "plex_instance_1"
TIDAL_INSTANCE_ID = "tidal--abc"
TRACK_KEY = "/library/metadata/12557"


def _no_route() -> requests.exceptions.ConnectionError:
    """Build the error plexapi raises for a server that is switched off."""
    return requests.exceptions.ConnectionError("[Errno 113] No route to host")


def _make_provider(*, loaded: bool = True) -> Any:
    """
    Create a PlexProvider for a local server, with the server and library stubbed.

    :param loaded: Whether the core finished loading the provider.
    """
    mock_mass = MagicMock()
    mock_config = MagicMock()
    mock_config.instance_id = INSTANCE_ID
    config_values = {"library_type": "music", "log_level": "INFO"}
    mock_config.get_value = lambda key, default=None: config_values.get(key, default)
    setup_data = {
        CONF_AUTH_TOKEN: AUTH_TOKEN_UNAUTH,
        CONF_LOCAL_SERVER_IP: "192.168.1.10",
        CONF_LOCAL_SERVER_PORT: 32400,
        CONF_LOCAL_SERVER_SSL: False,
        CONF_LOCAL_SERVER_VERIFY_CERT: False,
        CONF_LIBRARY_ID: "Server / Music",
        CONF_LIBRARY_TYPE: "music",
    }
    mock_mass.config.get = lambda key, default=None: (
        setup_data if str(key).endswith("/setup_data") else default
    )
    mock_mass.config.get_raw_provider_config_value = lambda _instance_id, _key: None
    mock_mass.config.decrypt_string = lambda value: value
    mock_manifest = MagicMock()
    mock_manifest.type = "music"
    mock_manifest.domain = "plex"

    provider = PlexProvider(mock_mass, mock_manifest, mock_config, SUPPORTED_FEATURES)
    # the playback reporter starts with the provider too, see test_playback_reporter.py
    provider.playback_reporter = MagicMock()
    provider._plex_server = MagicMock()
    provider._plex_library = MagicMock()
    provider.available = loaded
    return provider


def _tidal_provider() -> MagicMock:
    """Build a Tidal provider instance that resolves stream details."""

    async def _get_stream_details(item_id: str, media_type: MediaType) -> StreamDetails:
        return StreamDetails(
            provider=TIDAL_INSTANCE_ID,
            item_id=item_id,
            audio_format=AudioFormat(content_type=ContentType.FLAC),
            media_type=media_type,
            stream_type=StreamType.HTTP,
            path="http://localhost/track.flac",
        )

    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = TIDAL_INSTANCE_ID
    provider.get_stream_details = _get_stream_details
    return provider


async def test_a_lost_server_takes_the_provider_offline_until_it_is_reloaded() -> None:
    """A loaded provider whose server stops answering goes offline and asks for one reload."""
    provider = _make_provider()
    provider._plex_library.fetchItem.side_effect = _no_route()

    with pytest.raises(ProviderUnavailableError):
        await provider.get_stream_details(TRACK_KEY, MediaType.TRACK)

    assert provider.available is False
    provider.mass.call_later.assert_called_once_with(
        5,
        provider.mass.load_provider,
        INSTANCE_ID,
        allow_retry=True,
        task_id=f"load_provider_{INSTANCE_ID}",
    )

    # the server is not asked again, so a caller does not wait for another connect timeout
    with pytest.raises(ProviderUnavailableError):
        await provider.get_stream_details(TRACK_KEY, MediaType.TRACK)
    provider._plex_library.fetchItem.assert_called_once()
    provider.mass.call_later.assert_called_once()


async def test_a_call_in_flight_when_the_server_is_lost_asks_for_no_second_reload() -> None:
    """Calls that were already waiting on the server fail the same way and reload once."""
    provider = _make_provider()
    both_in_flight = threading.Barrier(2)

    def _fetch_item(*_args: Any) -> None:
        both_in_flight.wait(timeout=5)
        raise _no_route()

    provider._plex_library.fetchItem.side_effect = _fetch_item

    results = await asyncio.gather(
        provider.get_stream_details(TRACK_KEY, MediaType.TRACK),
        provider.get_stream_details(TRACK_KEY, MediaType.TRACK),
        return_exceptions=True,
    )

    assert [type(result) for result in results] == [ProviderUnavailableError] * 2
    provider.mass.call_later.assert_called_once()


async def test_an_unreachable_server_while_loading_fails_the_setup() -> None:
    """A provider that can not reach its server on load fails its setup, which the core retries."""
    provider = _make_provider(loaded=False)

    with (
        patch("music_assistant.providers.plex.PlexServer", side_effect=_no_route()),
        pytest.raises(SetupFailedError) as err,
    ):
        await provider.handle_async_init()

    assert isinstance(err.value.__cause__, requests.exceptions.ConnectionError)
    provider.mass.call_later.assert_not_called()


async def test_a_track_on_a_lost_plex_server_plays_from_its_other_source() -> None:
    """A library track plays from Tidal when its Plex server stops answering."""
    provider = _make_provider()
    provider._plex_library.fetchItem.side_effect = _no_route()
    plex_mapping = ProviderMapping(
        item_id=TRACK_KEY, provider_domain="plex", provider_instance=INSTANCE_ID
    )
    tidal_mapping = ProviderMapping(
        item_id="12557", provider_domain="tidal", provider_instance=TIDAL_INSTANCE_ID
    )
    track = Track(
        item_id="42",
        provider="library",
        name="15 Step",
        provider_mappings={plex_mapping, tidal_mapping},
    )

    streamdetails = await StreamsAudio(MagicMock())._source_selection.request_streamdetails(
        [(plex_mapping, provider), (tidal_mapping, _tidal_provider())], track
    )

    assert streamdetails is not None
    assert streamdetails.provider == TIDAL_INSTANCE_ID


async def test_the_library_watcher_keeps_running_when_the_server_is_lost() -> None:
    """Reading the library version of a lost server gives no version instead of an error."""
    provider = _make_provider()
    provider._plex_server.query.side_effect = _no_route()

    assert await provider._get_content_changed_at() is None
    assert await provider._get_content_changed_at() is None
    provider._plex_server.query.assert_called_once()
