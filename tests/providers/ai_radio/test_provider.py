"""Unit tests for AI Radio provider helper logic."""

from __future__ import annotations

import asyncio
import json
import logging
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import Scope
from music_assistant_models.enums import EventType, ImageType, ProviderFeature
from music_assistant_models.errors import InvalidDataError, SetupFailedError
from music_assistant_models.media_items import MediaItemImage

from music_assistant.models.plugin import AIEngine, PluginProvider, TTSEngine
from music_assistant.providers.ai_radio import provider as ai_radio_provider
from music_assistant.providers.ai_radio.constants import (
    CONF_AI_ENGINE,
    CONF_TTS_ENGINE,
    ENGINE_RETRY_DELAY,
)
from music_assistant.providers.ai_radio.models import DJQueueState
from music_assistant.providers.ai_radio.provider import AIRadioProvider
from tests.common import bind_queue_id, use_queue_id_binding


def _make_provider() -> AIRadioProvider:
    """Create a minimal AIRadioProvider object without full init."""
    provider = AIRadioProvider.__new__(AIRadioProvider)
    provider.signal_provider_event = MagicMock()  # type: ignore[method-assign, misc]
    return provider


@pytest.fixture
def provider(tmp_path: Path) -> AIRadioProvider:
    """Build a minimal AIRadioProvider instance for host/station CRUD tests."""
    instance = AIRadioProvider.__new__(AIRadioProvider)
    instance.logger = logging.getLogger("test.ai_radio.provider")
    instance._station_lock = asyncio.Lock()
    instance._stations = {}
    instance._hosts = {}
    instance._dj_queues = {}
    instance._hosts_file = tmp_path / "hosts.json"
    instance._sections = {item["id"]: item for item in instance._default_sections_template()}
    instance.signal_provider_event = MagicMock()  # type: ignore[method-assign, misc]
    return instance


@pytest.mark.asyncio
async def test_validate_station_does_not_mutate_shared_sections() -> None:
    """Keep shared hosts and sections untouched when a station payload is only validated."""
    provider = _make_provider()
    provider._stations = {}
    provider._sections = {}
    provider._hosts = {"host_a": {"id": "host_a", "name": "Host A"}}
    provider._station_lock = asyncio.Lock()
    station = {
        "id": "station_a",
        "name": "Station A",
        "source_playlist_id": "playlist-1",
        "source_playlist_provider": "library",
        "host_id": "host_a",
    }

    normalized = await provider.validate_station(station)

    assert normalized["host_id"] == "host_a"
    assert provider._sections == {}
    assert provider._hosts == {"host_a": {"id": "host_a", "name": "Host A"}}


@pytest.mark.asyncio
async def test_station_template_points_at_an_existing_host(provider: Any) -> None:
    """The template's host has to be one the install really has, or saving it is rejected."""
    provider._hosts = {
        "music_nerd": {"id": "music_nerd", "name": "Music nerd"},
        "chill_dj": {"id": "chill_dj", "name": "Chill DJ"},
    }

    template = await provider.station_template()

    # lowest by name, the order hosts are listed in
    assert template["host_id"] == "chill_dj"
    # the station validator rejects any other host, playlist aside
    filled_in = {**template, "source_playlist_id": "playlist-1"}
    assert (await provider.validate_station(filled_in))["host_id"] == "chill_dj"


@pytest.mark.asyncio
async def test_station_template_falls_back_to_the_host_template_id(provider: Any) -> None:
    """With no hosts yet, the template pairs with the host the host template creates."""
    template = await provider.station_template()

    assert template["host_id"] == "default_host"


@pytest.mark.asyncio
async def test_host_crud_roundtrip(provider: Any) -> None:
    """Create, list, fetch and delete a host through the public CRUD API."""
    template = await provider.host_template()
    saved = await provider.save_host(template)
    assert saved["id"] == "default_host"
    assert [h["id"] for h in await provider.list_hosts()] == ["default_host"]
    fetched = await provider.get_host("default_host")
    assert fetched["name"] == saved["name"]
    await provider.delete_host("default_host")
    assert await provider.list_hosts() == []


@pytest.mark.asyncio
async def test_list_host_presets_returns_every_preset_with_sections(provider: Any) -> None:
    """The presets command returns each bundled preset paired with its sections."""
    expected = provider._default_preset_hosts()

    presets = await provider.list_host_presets()

    assert len(presets) == len(expected)
    assert {entry["host"]["id"] for entry in presets} == {host["id"] for host, _ in expected}
    for entry in presets:
        assert set(entry) == {"host", "sections"}
        assert entry["sections"]


@pytest.mark.asyncio
async def test_list_host_presets_does_not_mutate_stored_state(provider: Any) -> None:
    """Presets are templates: fetching them must not touch stored hosts or sections."""
    presets = await provider.list_host_presets()

    presets[0]["host"]["name"] = "mutated"
    presets[0]["sections"][0]["name"] = "mutated"

    assert provider._hosts == {}
    fresh = await provider.list_host_presets()
    assert fresh[0]["host"]["name"] != "mutated"
    assert fresh[0]["sections"][0]["name"] != "mutated"


@pytest.mark.asyncio
async def test_save_section_leaves_the_stations_file_alone(provider: Any, tmp_path: Path) -> None:
    """Sections no longer live inside stations, so saving one must not rewrite them."""
    provider._sections_file = tmp_path / "sections.json"
    provider._stations_file = tmp_path / "stations.json"
    provider._stations_file.write_text("untouched")

    await provider.save_section(
        {"id": "New_Section", "name": "New Section", "type": "ai_text", "prompt": "Say something"}
    )

    assert "New_Section" in provider._sections
    assert provider._stations_file.read_text() == "untouched"


async def test_station_changes_reconcile_the_library_under_the_station_lock(
    provider: Any, tmp_path: Path
) -> None:
    """The library mirror is rebuilt while the station lock is still held."""
    provider._stations_file = tmp_path / "stations.json"
    provider._hosts = {"host_a": {"id": "host_a", "name": "Host A"}}
    locked_during_sync: list[bool] = []

    async def _sync() -> None:
        locked_during_sync.append(provider._station_lock.locked())

    provider._sync_show_library_items = _sync
    station = {
        "id": "station_a",
        "name": "Station A",
        "source_playlist_id": "playlist-1",
        "source_playlist_provider": "library",
        "host_id": "host_a",
    }

    await provider.save_station(station)
    await provider.delete_station("station_a")

    assert locked_during_sync == [True, True]


def _custom_image(name: str) -> MediaItemImage:
    """Create an uploaded picture as the metadata controller stores it."""
    return MediaItemImage(
        type=ImageType.THUMB,
        path=f"custom_images/{name}.png",
        provider="builtin",
        remotely_accessible=False,
    )


def _station_with_picture_support(provider: Any, tmp_path: Path) -> MagicMock:
    """Give the provider one station, a stub library mirror and a stub picture store."""
    provider._stations_file = tmp_path / "stations.json"
    provider._hosts = {"host_a": {"id": "host_a", "name": "Host A"}}
    provider._sync_show_library_items = AsyncMock()
    provider.mass = MagicMock()
    provider.mass.metadata.delete_custom_image = AsyncMock()
    provider.mass.metadata.get_image_proxy_id = MagicMock(return_value="proxy-id")
    provider._stations = {
        "station_a": {
            "id": "station_a",
            "name": "Station A",
            "source_playlist_id": "playlist-1",
            "source_playlist_provider": "library",
            "host_id": "host_a",
        }
    }
    return cast("MagicMock", provider.mass.metadata)


async def test_set_station_image_replaces_the_previous_picture(
    provider: Any, tmp_path: Path
) -> None:
    """A new upload is stored, persisted and mirrored, and the old picture file is deleted."""
    metadata = _station_with_picture_support(provider, tmp_path)
    metadata.store_custom_image = AsyncMock(
        side_effect=[_custom_image("one"), _custom_image("two")]
    )

    await provider.set_station_image("station_a", "data-one")
    station = await provider.set_station_image("station_a", "data-two")

    assert station["image"] == {**_custom_image("two").to_dict(), "proxy_id": "proxy-id"}
    metadata.store_custom_image.assert_awaited_with("data-two", "ai_radio.station_a")
    metadata.delete_custom_image.assert_awaited_once_with(_custom_image("one"))
    stored = json.loads(provider._stations_file.read_text())["stations"][0]
    assert stored["image"] == _custom_image("two").to_dict()
    assert provider._sync_show_library_items.await_count == 2


async def test_set_station_image_refuses_an_unknown_station(provider: Any, tmp_path: Path) -> None:
    """An unknown station stores no picture file."""
    metadata = _station_with_picture_support(provider, tmp_path)
    metadata.store_custom_image = AsyncMock()

    with pytest.raises(KeyError):
        await provider.set_station_image("nope", "data")

    metadata.store_custom_image.assert_not_awaited()


async def test_save_station_keeps_the_stored_picture(provider: Any, tmp_path: Path) -> None:
    """Saving a station keeps its stored picture and ignores a picture sent along with it."""
    _station_with_picture_support(provider, tmp_path)
    provider._stations["station_a"]["image"] = _custom_image("one").to_dict()
    payload = deepcopy(provider._stations["station_a"])
    payload["name"] = "Renamed"
    payload["image"] = _custom_image("someone_else").to_dict()

    station = await provider.save_station(payload)

    assert station["name"] == "Renamed"
    assert station["image"]["path"] == _custom_image("one").path
    assert provider._stations["station_a"]["image"] == _custom_image("one").to_dict()


async def test_save_station_ignores_a_picture_for_a_station_without_one(
    provider: Any, tmp_path: Path
) -> None:
    """A picture sent with a station save never becomes the station's picture."""
    _station_with_picture_support(provider, tmp_path)
    payload = deepcopy(provider._stations["station_a"])
    payload["image"] = _custom_image("someone_else").to_dict()

    station = await provider.save_station(payload)

    assert "image" not in station


async def test_remove_station_image_deletes_the_picture(provider: Any, tmp_path: Path) -> None:
    """Removing the picture persists the station without it and deletes the file."""
    metadata = _station_with_picture_support(provider, tmp_path)
    provider._stations["station_a"]["image"] = _custom_image("one").to_dict()

    station = await provider.remove_station_image("station_a")

    assert "image" not in station
    metadata.delete_custom_image.assert_awaited_once_with(_custom_image("one"))
    assert "image" not in json.loads(provider._stations_file.read_text())["stations"][0]


async def test_remove_station_image_without_a_picture_changes_nothing(
    provider: Any, tmp_path: Path
) -> None:
    """A station without a picture is left alone."""
    metadata = _station_with_picture_support(provider, tmp_path)

    await provider.remove_station_image("station_a")

    metadata.delete_custom_image.assert_not_awaited()
    provider._sync_show_library_items.assert_not_awaited()


async def test_delete_station_deletes_its_picture(provider: Any, tmp_path: Path) -> None:
    """Deleting a station also deletes its uploaded picture file."""
    metadata = _station_with_picture_support(provider, tmp_path)
    provider._stations["station_a"]["image"] = _custom_image("one").to_dict()

    await provider.delete_station("station_a")

    metadata.delete_custom_image.assert_awaited_once_with(_custom_image("one"))


async def test_delete_host_refuses_when_station_references_it(provider: Any) -> None:
    """Refuse to delete a host that a station still references."""
    saved = await provider.save_host(await provider.host_template())
    provider._stations["station_a"] = {
        "id": "station_a",
        "name": "Station A",
        "source_playlist_id": "p1",
        "source_playlist_provider": "library",
        "default_player_id": "",
        "max_duration_minutes": 0.0,
        "shuffle_source_tracks": True,
        "host_id": saved["id"],
    }
    with pytest.raises(InvalidDataError):
        await provider.delete_host(saved["id"])


@pytest.mark.asyncio
async def test_delete_host_refuses_when_it_is_an_active_queue_dj(provider: Any) -> None:
    """Refuse to delete a host that is the active DJ on a queue."""
    saved = await provider.save_host(await provider.host_template())
    provider._dj_queues["queue-1"] = DJQueueState(
        queue_id="queue-1",
        host_id=saved["id"],
        dj_session_id="dj0123456789",
    )

    with pytest.raises(InvalidDataError, match="is the active DJ on queues: queue-1"):
        await provider.delete_host(saved["id"])


def _make_engine_provider(
    plugins: list[Any],
    setup_values: dict[str, Any] | None = None,
) -> tuple[AIRadioProvider, list[Any], dict[str, Any]]:
    """
    Create a provider whose mass serves the given plugins.

    :return: The provider, the list its event subscribers land in, and the (plain text)
        stand-in for its stored setup_data.
    """
    provider = _make_provider()
    provider.config = cast("Any", SimpleNamespace(instance_id="ai_radio", setup_data={}))
    subscribers: list[Any] = []
    stored = dict(setup_values or {})

    def _subscribe(callback: Any, *_args: Any, **_kwargs: Any) -> Any:
        subscribers.append(callback)
        return lambda: subscribers.remove(callback)

    def _providers(feature: ProviderFeature, **_kwargs: Any) -> list[Any]:
        attribute = "get_ai_engines" if feature == ProviderFeature.AI_QUERY else "get_tts_engines"
        return [plugin for plugin in plugins if getattr(plugin, attribute).return_value]

    mass = MagicMock()
    mass.closing = False
    mass.subscribe.side_effect = _subscribe
    # mirror mass.create_task, which runs the coroutine up to its first suspension
    # before handing back the task
    mass.create_task.side_effect = lambda coro, **_kwargs: asyncio.Task(
        coro, loop=asyncio.get_running_loop(), eager_start=True
    )
    mass.get_providers_supporting_feature.side_effect = _providers
    mass.config.get_provider_setup_value.side_effect = lambda _instance_id, key, default=None: (
        stored.get(key, default)
    )
    # the default engines, stored by the AI core module
    defaults: dict[str, Any] = {}
    mass.config.get_raw_core_config_value.side_effect = lambda _domain, key, default=None: (
        defaults.get(key, default)
    )
    mass.config.set_raw_core_config_value.side_effect = lambda _domain, key, value: (
        defaults.__setitem__(key, value)
    )
    provider.mass = cast("Any", mass)
    provider.logger = logging.getLogger("test.ai_radio")
    provider._dj_queues = {}
    provider._unloading = False
    provider._engine_recheck_task = None
    provider._unregister_handles = []
    provider._update_setup_data = cast(  # type: ignore[method-assign]
        "Any", lambda key, value, **_kwargs: stored.__setitem__(key, value)
    )
    return provider, subscribers, stored


def _record_unload_with_error(provider: AIRadioProvider) -> list[Any]:
    """Capture the errors the provider unloads itself with instead of really unloading."""
    errors: list[Any] = []
    provider.unload_with_error = cast(  # type: ignore[method-assign]
        "Any", errors.append
    )
    return errors


def _make_engine_plugin(instance_id: str, ai_ids: list[str], tts_ids: list[str]) -> MagicMock:
    """Create a mock plugin provider exposing the given AI and TTS engines."""
    plugin = MagicMock(spec=PluginProvider)
    plugin.instance_id = instance_id
    plugin.get_ai_engines = AsyncMock(
        return_value=[AIEngine(id=engine, name=engine, provider=plugin) for engine in ai_ids]
    )
    plugin.get_tts_engines = AsyncMock(
        return_value=[TTSEngine(id=engine, name=engine, provider=plugin) for engine in tts_ids]
    )
    return plugin


def _default_engines(provider: AIRadioProvider) -> tuple[Any, Any]:
    """Return the stored default text and speech engine."""
    config = provider.mass.config
    return (
        config.get_raw_core_config_value("ai", "text_engine"),
        config.get_raw_core_config_value("ai", "speech_engine"),
    )


async def test_wait_for_engines_follows_the_default_engines() -> None:
    """An instance without a selection of its own runs on the defaults and waits for nothing."""
    provider, subscribers, stored = _make_engine_provider(
        [_make_engine_plugin("p1", ["ai"], ["tts"])]
    )

    await provider._wait_for_engines()

    assert stored == {}
    assert _default_engines(provider) == ("p1/ai", "p1/tts")
    assert subscribers == []


async def test_wait_for_engines_rejects_a_default_engine_that_disappeared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A default that no longer exists is never substituted by another engine."""
    provider, _, _ = _make_engine_provider(
        [_make_engine_plugin("p1", ["ai"], ["tts"])],
        setup_values={CONF_AI_ENGINE: "global"},
    )
    provider.mass.config.set_raw_core_config_value("ai", "text_engine", "p1/gone")
    monkeypatch.setattr(ai_radio_provider, "ENGINE_DISCOVERY_TIMEOUT", 0.05)

    with pytest.raises(SetupFailedError) as error:
        async with asyncio.timeout(1):
            await provider._wait_for_engines()

    assert error.value.translation_key == "ai_radio_no_ai_engine"
    assert _default_engines(provider)[0] == "p1/gone"


async def test_wait_for_engines_keeps_an_existing_selection() -> None:
    """A stored selection survives the load instead of being reseeded to the first engine."""
    provider, _, stored = _make_engine_provider(
        [_make_engine_plugin("p1", ["ai", "other"], ["tts"])],
        setup_values={CONF_AI_ENGINE: "p1/other"},
    )

    await provider._wait_for_engines()

    assert stored[CONF_AI_ENGINE] == "p1/other"


async def test_wait_for_engines_fails_the_load_when_no_engine_appears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider without engines refuses to load so the UI offers a reconfigure."""
    provider, subscribers, stored = _make_engine_provider([])
    monkeypatch.setattr(ai_radio_provider, "ENGINE_DISCOVERY_TIMEOUT", 0.05)

    with pytest.raises(SetupFailedError) as error:
        async with asyncio.timeout(1):
            await provider._wait_for_engines()

    assert error.value.translation_key == "ai_radio_no_ai_engine"
    assert stored == {}
    assert subscribers == []


async def test_wait_for_engines_fails_when_only_the_tts_engine_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported error names the engine kind that is actually missing."""
    provider, _, _ = _make_engine_provider([_make_engine_plugin("p1", ["ai"], [])])
    monkeypatch.setattr(ai_radio_provider, "ENGINE_DISCOVERY_TIMEOUT", 0.05)

    with pytest.raises(SetupFailedError) as error:
        async with asyncio.timeout(1):
            await provider._wait_for_engines()

    assert error.value.translation_key == "ai_radio_no_tts_engine"


async def test_wait_for_engines_resumes_when_a_supplier_loads_later() -> None:
    """A plugin that finishes loading after AI Radio still satisfies the bounded wait."""
    plugins: list[Any] = []
    provider, subscribers, stored = _make_engine_provider(plugins)

    task = asyncio.create_task(provider._wait_for_engines())
    while not subscribers:
        await asyncio.sleep(0)
    plugins.append(_make_engine_plugin("p1", ["ai"], ["tts"]))
    for callback in list(subscribers):
        callback(MagicMock())

    await task

    assert stored == {}
    assert _default_engines(provider) == ("p1/ai", "p1/tts")
    assert subscribers == []


async def test_wait_for_engines_rejects_a_configured_engine_that_disappeared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concrete selection that no longer exists is never substituted by another engine."""
    provider, _, stored = _make_engine_provider(
        [_make_engine_plugin("p1", ["ai"], ["tts"])],
        setup_values={CONF_AI_ENGINE: "p1/gone"},
    )
    monkeypatch.setattr(ai_radio_provider, "ENGINE_DISCOVERY_TIMEOUT", 0.05)

    with pytest.raises(SetupFailedError) as error:
        async with asyncio.timeout(1):
            await provider._wait_for_engines()

    assert error.value.translation_key == "ai_radio_no_ai_engine"
    assert stored[CONF_AI_ENGINE] == "p1/gone"


async def test_providers_updated_leaves_a_healthy_selection_alone() -> None:
    """A providers change that does not affect the engines is a no-op."""
    provider, _, _ = _make_engine_provider(
        [_make_engine_plugin("p1", ["ai"], ["tts"])],
        setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"},
    )
    errors = _record_unload_with_error(provider)

    await provider._on_providers_updated(MagicMock())

    assert provider._engine_recheck_task is None
    assert errors == []


async def test_providers_updated_unloads_when_an_engine_stays_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An engine removed after the load surfaces as a provider error instead of at playtime."""
    plugins: list[Any] = [_make_engine_plugin("p1", ["ai"], ["tts"])]
    provider, _, _ = _make_engine_provider(
        plugins,
        setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"},
    )
    errors = _record_unload_with_error(provider)
    monkeypatch.setattr(ai_radio_provider, "ENGINE_RECHECK_GRACE", 0.05)
    plugins.clear()

    await provider._on_providers_updated(MagicMock())
    assert provider._engine_recheck_task is not None
    async with asyncio.timeout(1):
        await provider._engine_recheck_task

    assert [error.translation_key for error in errors] == ["ai_radio_no_ai_engine"]


async def test_providers_updated_survives_a_supplier_reload() -> None:
    """A plugin reload briefly takes its engines with it, which must not unload AI Radio."""
    plugins: list[Any] = []
    provider, subscribers, _ = _make_engine_provider(
        plugins,
        setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"},
    )
    errors = _record_unload_with_error(provider)

    await provider._on_providers_updated(MagicMock())
    assert provider._engine_recheck_task is not None
    assert subscribers
    plugins.append(_make_engine_plugin("p1", ["ai"], ["tts"]))
    for callback in list(subscribers):
        callback(MagicMock())
    await provider._engine_recheck_task

    assert errors == []
    assert subscribers == []


async def test_providers_updated_ignored_while_closing() -> None:
    """The watch does not act on a providers change while the server is closing."""
    provider, _, _ = _make_engine_provider(
        [], setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"}
    )
    errors = _record_unload_with_error(provider)
    cast("Any", provider.mass).closing = True

    await provider._on_providers_updated(MagicMock())

    assert provider._engine_recheck_task is None
    assert errors == []


async def test_providers_updated_ignored_while_unloading() -> None:
    """A providers change landing during our own unload is not acted on."""
    provider, _, _ = _make_engine_provider(
        [], setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"}
    )
    errors = _record_unload_with_error(provider)
    provider._unloading = True

    await provider._on_providers_updated(MagicMock())

    assert provider._engine_recheck_task is None
    assert errors == []


async def test_providers_updated_keeps_a_single_recheck_in_flight() -> None:
    """Providers changes arriving during the grace period do not stack up rechecks."""
    plugins: list[Any] = []
    provider, subscribers, _ = _make_engine_provider(
        plugins,
        setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"},
    )
    _record_unload_with_error(provider)

    await provider._on_providers_updated(MagicMock())
    first_task = provider._engine_recheck_task
    assert first_task is not None
    assert subscribers
    await provider._on_providers_updated(MagicMock())

    assert provider._engine_recheck_task is first_task
    assert cast("Any", provider.mass).create_task.call_count == 1
    plugins.append(_make_engine_plugin("p1", ["ai"], ["tts"]))
    for callback in list(subscribers):
        callback(MagicMock())
    await first_task


async def test_loaded_in_mass_watches_the_loaded_providers() -> None:
    """Loading the provider wires up the engine watch, and unloading tears it down."""
    provider, subscribers, _ = _make_engine_provider(
        [_make_engine_plugin("p1", ["ai"], ["tts"])],
        setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"},
    )

    await provider.loaded_in_mass()

    subscribe_calls = cast("Any", provider.mass).subscribe.call_args_list
    assert subscribe_calls[0].args == (
        provider._on_providers_updated,
        EventType.PROVIDERS_UPDATED,
    )
    assert subscribe_calls[1].args == (
        provider._on_dj_queue_event,
        (
            EventType.QUEUE_ADDED,
            EventType.QUEUE_ITEMS_UPDATED,
            EventType.QUEUE_UPDATED,
            EventType.PLAYER_REMOVED,
        ),
    )
    assert subscribers == [provider._on_providers_updated, provider._on_dj_queue_event]

    await provider.unload()

    assert subscribers == []


async def test_loading_moves_a_dj_stored_under_a_player_id_to_its_queue(tmp_path: Path) -> None:
    """A DJ stored under the id of a player whose queue has an id of its own moves at the load."""
    provider, _, _ = _make_engine_provider(
        [_make_engine_plugin("p1", ["ai"], ["tts"])],
        setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"},
    )
    use_queue_id_binding(provider.mass.player_queues)
    queue_id = bind_queue_id(provider.mass.player_queues, "living")
    provider._hosts = {"rick": {"id": "rick", "name": "Rick"}}
    provider._dj_lock = asyncio.Lock()
    provider._dj_file = tmp_path / "queue_dj.json"
    provider._dj_file.write_text(
        json.dumps({"version": 1, "queues": {"living": {"host_id": "rick"}}})
    )
    await provider._load_queue_dj()
    replans = MagicMock()
    provider._schedule_replan = replans  # type: ignore[method-assign]

    await provider.loaded_in_mass()

    assert list(provider._dj_queues) == [queue_id]
    assert list(json.loads(provider._dj_file.read_text())["queues"]) == [queue_id]
    replans.assert_called_once_with(queue_id)


async def test_queue_dj_commands_are_registered_as_queue_control() -> None:
    """Reading and arming the queue DJ menu are both queue-scoped, not provider config."""
    provider, _, _ = _make_engine_provider(
        [_make_engine_plugin("p1", ["ai"], ["tts"])],
        setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"},
    )

    await provider.loaded_in_mass()

    scopes = {
        call.args[0]: call.kwargs["required_scope"]
        for call in cast("Any", provider.mass).register_api_command.call_args_list
    }
    assert scopes["ai_radio/queue_dj/set"] == Scope.QUEUES_CONTROL
    assert scopes["ai_radio/queue_dj/status"] == Scope.QUEUES_CONTROL


async def test_unload_cancels_an_in_flight_engine_recheck() -> None:
    """Unloading stops a running grace period instead of letting it report an error."""
    provider, subscribers, _ = _make_engine_provider(
        [], setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"}
    )
    errors = _record_unload_with_error(provider)

    await provider._on_providers_updated(MagicMock())
    recheck_task = provider._engine_recheck_task
    assert recheck_task is not None
    assert subscribers
    await provider.unload()

    with pytest.raises(asyncio.CancelledError):
        await recheck_task
    assert provider._unloading is True
    assert errors == []


async def test_unload_on_removal_prunes_the_mirrored_library_rows() -> None:
    """Removing the plugin removes its mirrored radio rows; a plain unload keeps them."""
    provider, _, _ = _make_engine_provider([])
    remover = AsyncMock()
    provider._remove_show_library_items = remover  # type: ignore[method-assign]

    await provider.unload()
    remover.assert_not_awaited()

    await provider.unload(is_removed=True)
    remover.assert_awaited_once()


async def test_unload_cancels_an_in_flight_queue_dj_replan() -> None:
    """Unloading stops replan work that is still running for an armed queue."""
    provider, _, _ = _make_engine_provider([])

    async def _never_returns() -> None:
        await asyncio.sleep(3600)

    replan_task = asyncio.ensure_future(_never_returns())
    provider._dj_queues["queue-1"] = DJQueueState(
        queue_id="queue-1",
        host_id="rick",
        dj_session_id="dj0123456789",
        task=replan_task,
    )

    await provider.unload()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(replan_task, timeout=5)


async def test_engine_recheck_stays_silent_when_the_provider_unloads_during_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unload surfacing as the wait's timeout is not reported as an engine error."""
    provider, _, _ = _make_engine_provider(
        [], setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"}
    )
    errors = _record_unload_with_error(provider)
    monkeypatch.setattr(ai_radio_provider, "ENGINE_RECHECK_GRACE", 0.05)

    await provider._on_providers_updated(MagicMock())
    recheck_task = provider._engine_recheck_task
    assert recheck_task is not None
    provider._unloading = True
    await recheck_task

    assert errors == []
    assert cast("Any", provider.mass).call_later.call_count == 0


async def test_engine_recheck_stays_silent_when_the_server_closes_during_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shutdown surfacing as the wait's timeout is not reported as an engine error."""
    provider, _, _ = _make_engine_provider(
        [], setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"}
    )
    errors = _record_unload_with_error(provider)
    monkeypatch.setattr(ai_radio_provider, "ENGINE_RECHECK_GRACE", 0.05)

    await provider._on_providers_updated(MagicMock())
    recheck_task = provider._engine_recheck_task
    assert recheck_task is not None
    cast("Any", provider.mass).closing = True
    await recheck_task

    assert errors == []
    assert cast("Any", provider.mass).call_later.call_count == 0


async def test_engine_watchdog_arms_a_reload_after_unloading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unload arms the reload that picks the provider back up once engines return."""
    provider, _, _ = _make_engine_provider(
        [], setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"}
    )
    errors = _record_unload_with_error(provider)
    monkeypatch.setattr(ai_radio_provider, "ENGINE_RECHECK_GRACE", 0.05)

    await provider._on_providers_updated(MagicMock())
    recheck_task = provider._engine_recheck_task
    assert recheck_task is not None
    # the watch waits out the grace, not the (much shorter) discovery timeout of the load
    async with asyncio.timeout(1):
        await recheck_task

    assert [error.translation_key for error in errors] == ["ai_radio_no_ai_engine"]
    retry = cast("Any", provider.mass).call_later.call_args
    assert retry.args == (ENGINE_RETRY_DELAY, provider.mass.load_provider, "ai_radio")
    assert retry.kwargs == {"allow_retry": True, "task_id": "load_provider_ai_radio"}


async def test_stations_are_played_by_everyone_and_edited_by_admins() -> None:
    """Listing and playing a station takes what playing anything takes; editing configures it."""
    provider, _, _ = _make_engine_provider(
        [_make_engine_plugin("p1", ["ai"], ["tts"])],
        setup_values={CONF_AI_ENGINE: "p1/ai", CONF_TTS_ENGINE: "p1/tts"},
    )

    await provider.loaded_in_mass()

    scopes = {
        call.args[0]: call.kwargs["required_scope"]
        for call in cast("Any", provider.mass).register_api_command.call_args_list
    }
    for command in (
        "ai_radio/stations/list",
        "ai_radio/stations/get",
        "ai_radio/sections/list",
        "ai_radio/sections/get",
    ):
        assert scopes[command] == Scope.LIBRARY_READ
    for command in (
        "ai_radio/hosts/list",
        "ai_radio/hosts/get",
        "ai_radio/hosts/template",
        "ai_radio/hosts/presets/list",
        "ai_radio/engines/tts/list",
        "ai_radio/stations/template",
        "ai_radio/stations/validate",
        "ai_radio/sections/template",
    ):
        assert scopes[command] == Scope.CONFIG_PROVIDERS_READ
    for command in (
        "ai_radio/stations/save",
        "ai_radio/stations/delete",
        "ai_radio/stations/set_image",
        "ai_radio/stations/remove_image",
        "ai_radio/sections/save",
        "ai_radio/sections/delete",
        "ai_radio/hosts/save",
        "ai_radio/hosts/delete",
    ):
        assert scopes[command] == Scope.CONFIG_PROVIDERS_WRITE
