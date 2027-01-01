"""Radio browse can restart an ended station without continuing its old session."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from unittest.mock import AsyncMock, Mock, patch

import pytest
from music_assistant_models.enums import ProviderFeature
from music_assistant_models.media_items import BrowseFolder
from music_assistant_models.media_items import Track as MATrack
from ya_passport_auth import SecretStr
from yandex_music import ClientAsync, Track

from music_assistant.controllers.cache import CacheController
from music_assistant.providers.yandex_music.api_client import YandexMusicClient
from music_assistant.providers.yandex_music.browse import _BrowseRouter
from music_assistant.providers.yandex_music.constants import CONF_WAVE_PRESETS_DATA
from music_assistant.providers.yandex_music.provider import YandexMusicProvider, _WaveState

from .conftest import use_real_create_task


def attach_real_cache(provider: YandexMusicProvider) -> CacheController:
    """Exercise the core cache policy with an isolated database boundary."""
    provider.mass.config = Mock(get_raw_core_config_value=Mock(return_value="INFO"))
    cache = CacheController(provider.mass)
    cache.database = Mock(get_row=AsyncMock(return_value=None), upsert=AsyncMock())
    provider.mass.cache = cache
    use_real_create_task(provider.mass)
    return cache


async def finish_background_tasks(provider: YandexMusicProvider) -> None:
    """Wait until the tasks the provider started in the background have finished."""
    # gathering only finished tasks does not suspend, so the loop would never untrack them
    while pending := [t for t in provider.mass._tracked_tasks.values() if not t.done()]:
        await asyncio.gather(*pending)


@pytest.fixture
def radio_provider() -> tuple[YandexMusicProvider, ClientAsync]:
    """Use real routing, session state and library parsing with an offline transport."""
    raw = ClientAsync()
    client = YandexMusicClient(SecretStr("fake_token"))
    client._client = raw
    provider = YandexMusicProvider.__new__(YandexMusicProvider)
    provider._client = client
    provider.logger = logging.getLogger(__name__)
    provider.mass = Mock()
    provider.mass.metadata.locale = "en_US"
    provider.manifest = Mock(domain="yandex_music")
    provider.config = Mock(instance_id="yandex_music_instance")
    provider.config.get_value.side_effect = lambda key: (
        '[{"name":"Russian","language":"russian"}]' if key == CONF_WAVE_PRESETS_DATA else None
    )
    provider._supported_features = {ProviderFeature.BROWSE}
    provider._wave_states = {}
    provider._browse_router = _BrowseRouter(provider)
    return provider, raw


@pytest.mark.parametrize("ended", [False, True])
async def test_recommendations_restart_only_ended_wave(
    radio_provider: tuple[YandexMusicProvider, ClientAsync], ended: bool
) -> None:
    """Refreshing discovery restarts ended sessions and preserves active playback."""
    provider, raw = radio_provider
    cache = attach_real_cache(provider)
    wave = provider._get_wave_state("user:onyourwave")
    wave.session_id = "old"
    wave.batch_id = "old-batch"
    wave.last_track_id = "42"
    wave.radio_started_sent = True
    wave.settings = {"language": "russian"}
    wave.ended = ended
    responses = iter(
        [
            {
                "radioSessionId": "fresh" if ended else "old",
                "batchId": "fresh-batch",
                "terminated": not ended,
                "sequence": [{"type": "track", "track": {"id": 43}, "liked": False}],
            },
            [{"id": 43}],
            {"terminated": True},
        ]
    )

    async def respond(url: str, *_args: object, **_kwargs: object) -> object:
        if "feedback" in url:
            return {}
        return next(responses)

    post = AsyncMock(side_effect=respond)
    with (
        patch.object(raw.request, "post", post),
        patch.object(provider.mass.translations, "get_translation", Mock(return_value=None)),
    ):
        async with cache.handle_refresh(True):
            folder = await provider._get_my_wave_recommendations()
        assert folder is not None
        assert [item.item_id.split("@", 1)[0] for item in folder.items] == ["43"]
        assert wave.session_id == ("fresh" if ended else "old")
        assert wave.settings == {"language": "russian"}
        assert wave.radio_started_sent is not ended
        assert wave.ended
        calls_before_continuation = post.await_count
        assert await provider._fetch_rotor_session_batch(wave, "user:onyourwave") == ([], None)
        assert post.await_count == calls_before_continuation
    creations = [call for call in post.await_args_list if "/rotor/session/new" in call.args[0]]
    assert len(creations) == int(ended)
    if ended:
        assert "settingLanguage:russian" in creations[0].kwargs["json"]["seeds"]
    feedback = [call for call in post.await_args_list if "feedback" in call.args[0]]
    assert not feedback


@pytest.mark.parametrize(
    ("suffix", "station"),
    [
        ("my_wave", "user:onyourwave"),
        ("my_wave_modes/discover", "user:onyourwave#discover"),
        ("my_wave_presets/0", "user:onyourwave#preset_0"),
        ("waves/genre/rock", "genre:rock"),
    ],
)
async def test_fresh_browse_restarts_ended_station(
    radio_provider: tuple[YandexMusicProvider, ClientAsync], suffix: str, station: str
) -> None:
    """Load more stops after termination, but opening the station again starts it fresh."""
    provider, raw = radio_provider
    wave = _WaveState()
    wave.session_id = "old"
    wave.last_track_id = "42"
    wave.batch_id = "old-batch"
    wave.playlist_next_cursor = "42"
    wave.radio_started_sent = True
    wave.seen_track_ids.add("42")
    wave.settings = {"language": "russian"}
    provider._wave_states[station] = wave
    path = f"{provider.instance_id}://{suffix}"
    responses = iter(
        [
            {
                "terminated": True,
                "batchId": "final",
                "sequence": [{"type": "track", "track": {"id": 43}, "liked": False}],
            },
            [{"id": 43}],
            {
                "radioSessionId": "fresh",
                "batchId": "fresh-batch",
                "sequence": [{"type": "track", "track": {"id": 43}, "liked": False}],
            },
            [{"id": 43}],
            {"terminated": True},
        ]
    )

    async def respond(url: str, *_args: object, **_kwargs: object) -> object:
        if "feedback" in url:
            return {}
        return next(responses)

    post = AsyncMock(side_effect=respond)
    with (
        patch.object(raw.request, "post", post),
        patch.object(raw.request, "get", AsyncMock(return_value=[])),
    ):
        assert any(item.item_id.startswith("43@") for item in await provider.browse(f"{path}/next"))
        wave.prefetched = [Track(id=44)]
        await provider.browse(path)
    creations = [call for call in post.await_args_list if "/rotor/session/new" in call.args[0]]
    assert len(creations) == 1
    assert "settingLanguage:russian" in creations[0].kwargs["json"]["seeds"]
    wave = provider._wave_states[station]
    assert wave.session_id == "fresh"
    assert wave.batch_id == "fresh-batch"
    assert not wave.prefetched
    assert wave.playlist_next_cursor is None
    assert wave.seen_track_ids == {"43"}
    assert wave.radio_started_sent
    feedback = [call for call in post.await_args_list if "feedback" in call.args[0]]
    assert len(feedback) == 1
    assert "fresh" in feedback[0].args[0]


@pytest.mark.parametrize(
    "suffix",
    ["my_wave", "my_wave_modes/discover", "my_wave_presets/0", "waves/genre/rock"],
)
async def test_terminal_initial_browse_stops_pagination_and_allows_fresh_start(
    radio_provider: tuple[YandexMusicProvider, ClientAsync], suffix: str
) -> None:
    """A station finished at creation can be opened again without reviving pagination."""
    provider, raw = radio_provider
    path = f"{provider.instance_id}://{suffix}"
    sessions = iter(["first", "second"])

    async def respond(url: str, *_args: object, **_kwargs: object) -> object:
        if "/rotor/session/new" in url:
            return {
                "radioSessionId": next(sessions),
                "batchId": "final-batch",
                "terminated": True,
                "sequence": [{"type": "track", "track": {"id": 43}, "liked": False}],
            }
        if "feedback" in url:
            return {}
        if url.endswith("/tracks"):
            return [{"id": 43}]
        raise AssertionError(f"Unexpected request: {url}")

    post = AsyncMock(side_effect=respond)
    with (
        patch.object(raw.request, "post", post),
        patch.object(raw.request, "get", AsyncMock(return_value=[])),
    ):
        for _ in range(2):
            items = await provider.browse(path)
            assert any(item.item_id.startswith("43@") for item in items)
            assert not any(
                isinstance(item, BrowseFolder) and "/next" in item.path for item in items
            )
            calls_before_pagination = post.await_count
            assert not await provider.browse(f"{path}/next")
            assert post.await_count == calls_before_pagination
    creations = [call for call in post.await_args_list if "/rotor/session/new" in call.args[0]]
    assert len(creations) == 2


@pytest.mark.parametrize(
    ("suffix", "station"),
    [
        ("my_wave/next", "user:onyourwave"),
        ("my_wave_modes/discover/next", "user:onyourwave#discover"),
        ("my_wave_presets/0/next", "user:onyourwave#preset_0"),
        ("waves/genre/rock/next", "genre:rock"),
    ],
)
@pytest.mark.parametrize("ended", [False, True])
async def test_browse_pagination_follows_session_completion(
    radio_provider: tuple[YandexMusicProvider, ClientAsync], suffix: str, station: str, ended: bool
) -> None:
    """Tracks stay playable, and only active sessions offer a pagination folder."""
    provider, raw = radio_provider
    wave = _WaveState()
    wave.session_id = "old"
    wave.last_track_id = "42"
    wave.radio_started_sent = True
    provider._wave_states[station] = wave
    post = AsyncMock(
        side_effect=[
            {
                "terminated": ended,
                "batchId": "final",
                "sequence": [{"type": "track", "track": {"id": 43}, "liked": False}],
            },
            [{"id": 43}],
        ]
    )
    with (
        patch.object(raw.request, "post", post),
        patch.object(raw.request, "get", AsyncMock(return_value=[])),
    ):
        items = await provider.browse(f"{provider.instance_id}://{suffix}")
    assert [item.item_id for item in items if not isinstance(item, BrowseFolder)] == [
        f"43@{station}"
    ]
    assert any(isinstance(item, BrowseFolder) for item in items) is not ended
    assert wave.batch_id == "final"


@pytest.mark.parametrize(
    "suffix", ["my_wave", "my_wave_modes/discover", "my_wave_presets/0", "playlist"]
)
async def test_opening_active_my_wave_keeps_playback_session(
    radio_provider: tuple[YandexMusicProvider, ClientAsync], suffix: str
) -> None:
    """Viewing an active station keeps its session, settings and buffered tracks."""
    provider, raw = radio_provider
    attach_real_cache(provider)
    station = {
        "my_wave_modes/discover": "user:onyourwave#discover",
        "my_wave_presets/0": "user:onyourwave#preset_0",
    }.get(suffix, "user:onyourwave")
    wave = _WaveState()
    wave.session_id = "active"
    wave.batch_id = "active-batch"
    wave.last_track_id = "42"
    wave.playlist_next_cursor = "42"
    wave.radio_started_sent = True
    wave.seen_track_ids.update({"42", "43"})
    wave.settings = {"language": "russian"}
    wave.prefetched = [Track(id=44)]
    provider._wave_states[station] = wave

    async def respond(url: str, *_args: object, **_kwargs: object) -> object:
        if "/rotor/session/new" in url:
            return {"radioSessionId": "replacement", "sequence": []}
        if "/rotor/session/active/tracks" in url:
            return {
                "batchId": "next",
                "sequence": [{"type": "track", "track": {"id": 43}, "liked": False}],
            }
        assert url.endswith("/tracks"), url
        return [{"id": 43}]

    post = AsyncMock(side_effect=respond)
    with patch.object(raw.request, "post", post):
        if suffix == "playlist":
            item_ids = [
                track.item_id for track in await provider.get_playlist_tracks("my_wave", page=0)
            ]
        else:
            item_ids = [
                item.item_id for item in await provider.browse(f"{provider.instance_id}://{suffix}")
            ]
    assert f"43@{station}" in item_ids
    assert wave.session_id == "active"
    assert wave.radio_started_sent
    assert [track.id for track in wave.prefetched] == [44]
    assert wave.settings == {"language": "russian"}
    assert not any(
        "/new" in call.args[0] or "/feedback" in call.args[0] for call in post.await_args_list
    )


@pytest.mark.parametrize("expired", [False, True])
async def test_playlist_ui_cache_and_live_playback(
    radio_provider: tuple[YandexMusicProvider, ClientAsync], expired: bool
) -> None:
    """UI uses fresh cached pages; expired views and playback fetch synchronously."""
    provider, raw = radio_provider
    cache = attach_real_cache(provider)
    assert cache.database is not None
    cached_track = MATrack(
        item_id="99@user:onyourwave",
        provider=provider.instance_id,
        name="Cached",
        provider_mappings=set(),
    )
    row = {
        "data": json.dumps([cached_track.to_dict()]),
        "checksum": None,
        "persistent": False,
        "expires": int(time.time()) + (-3600 if expired else 3600),
    }
    cache.database = Mock(get_row=AsyncMock(return_value=row), upsert=AsyncMock())
    wave = _WaveState()
    wave.session_id = "active"
    wave.last_track_id = "42"
    wave.radio_started_sent = True
    provider._wave_states["user:onyourwave"] = wave
    responses = []
    for track_id in [43, 44] if expired else [44]:
        responses.extend(
            [
                {
                    "batchId": "next",
                    "sequence": [{"type": "track", "track": {"id": track_id}, "liked": False}],
                },
                [{"id": track_id}],
                {},
            ]
        )
    post = AsyncMock(side_effect=responses)
    with patch.object(raw.request, "post", post):
        viewed = await provider.get_playlist_tracks("my_wave", page=0)
        assert [track.item_id for track in viewed] == [f"{43 if expired else 99}@user:onyourwave"]
        assert post.await_count == (3 if expired else 0)
        assert wave.session_id == "active"
        async with cache.handle_refresh(True):
            played = await provider.get_playlist_tracks("my_wave", page=0)
        assert [track.item_id for track in played] == ["44@user:onyourwave"]
    assert wave.session_id == "active"
    assert not any(
        "/new" in call.args[0] or "/feedback" in call.args[0] for call in post.await_args_list
    )
    await finish_background_tasks(provider)


@pytest.mark.parametrize("cached_empty_page", [False, True])
async def test_my_wave_playlist_restarts_on_page_zero_only(
    radio_provider: tuple[YandexMusicProvider, ClientAsync], cached_empty_page: bool
) -> None:
    """Fresh playback restarts completed sessions while later pages remain terminal."""
    provider, raw = radio_provider
    cache = attach_real_cache(provider)
    row = (
        {
            "data": "[]",
            "checksum": None,
            "persistent": False,
            "expires": int(time.time()) + 3600,
        }
        if cached_empty_page
        else None
    )
    cache.database = Mock(get_row=AsyncMock(return_value=row), upsert=AsyncMock())
    wave = _WaveState()
    wave.session_id = "old"
    wave.last_track_id = "42"
    wave.radio_started_sent = True
    wave.settings = {"language": "russian"}
    provider._wave_states["user:onyourwave"] = wave
    responses = iter(
        [
            {"terminated": True},
            {
                "radioSessionId": "fresh",
                "batchId": "fresh-batch",
                "sequence": [{"type": "track", "track": {"id": 43}, "liked": False}],
            },
            [{"id": 43}],
            {"terminated": True},
            {
                "radioSessionId": "fresh-again",
                "batchId": "next-batch",
                "sequence": [{"type": "track", "track": {"id": 44}, "liked": False}],
            },
            [{"id": 44}],
            {"terminated": True},
        ]
    )

    async def respond(url: str, *_args: object, **_kwargs: object) -> object:
        if "feedback" in url:
            return {}
        return next(responses)

    post = AsyncMock(side_effect=respond)
    async with cache.handle_refresh(True):
        with patch.object(raw.request, "post", post):
            assert await provider.get_rotor_station_tracks("user:onyourwave") == ([], None)
            tracks = await provider.get_playlist_tracks("my_wave", page=0)
            assert [track.item_id for track in tracks] == ["43@user:onyourwave"]
            assert wave.session_id == "fresh"
            after_completion = post.await_count
            assert await provider.get_playlist_tracks("my_wave", page=1) == []
            assert await provider.get_playlist_tracks("my_wave", page=2) == []
            assert post.await_count == after_completion
            tracks = await provider.get_playlist_tracks("my_wave", page=0)
            assert [track.item_id for track in tracks] == ["44@user:onyourwave"]
    creations = [call for call in post.await_args_list if "/rotor/session/new" in call.args[0]]
    assert len(creations) == 2
    assert all("settingLanguage:russian" in call.kwargs["json"]["seeds"] for call in creations)
    feedback = [call for call in post.await_args_list if "feedback" in call.args[0]]
    assert len(feedback) == 2
    assert "fresh/feedback" in feedback[0].args[0]
    assert "fresh-again/feedback" in feedback[1].args[0]
    await finish_background_tasks(provider)


async def test_my_wave_playlist_later_page_continues_active_session(
    radio_provider: tuple[YandexMusicProvider, ClientAsync],
) -> None:
    """Playlist pagination keeps its session and delivers the final batch once."""
    provider, raw = radio_provider
    attach_real_cache(provider)
    wave = _WaveState()
    wave.session_id = "active"
    wave.last_track_id = "42"
    wave.playlist_next_cursor = "42"
    wave.seen_track_ids.add("42")
    wave.radio_started_sent = True
    provider._wave_states["user:onyourwave"] = wave
    post = AsyncMock(
        side_effect=[
            {
                "terminated": True,
                "batchId": "final",
                "sequence": [{"type": "track", "track": {"id": 43}, "liked": False}],
            },
            [{"id": 43}],
        ]
    )
    with patch.object(raw.request, "post", post):
        tracks = await provider.get_playlist_tracks("my_wave", page=1)
        assert [track.item_id for track in tracks] == ["43@user:onyourwave"]
        assert await provider.get_playlist_tracks("my_wave", page=2) == []
    assert post.await_count == 2
    assert "/rotor/session/active/tracks" in post.await_args_list[0].args[0]
    assert wave.session_id == "active"
    assert wave.batch_id == "final"
