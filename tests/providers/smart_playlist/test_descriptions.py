"""Tests for the Smart Playlist plugin provider."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import (
    ProviderFeature,
    ProviderType,
)
from music_assistant_models.errors import (
    ProviderUnavailableError,
)
from music_assistant_models.media_items import (
    Playlist,
    ProviderMapping,
)
from music_assistant_models.media_items.metadata import MediaItemMetadata

from music_assistant.models.plugin import AIEngine, PluginProvider
from music_assistant.providers.smart_playlist import (
    MAX_AI_DESCRIPTION_BYTES,
)
from music_assistant.providers.smart_playlist.helpers import (
    RULES_FILENAME,
    SmartPlaylistRules,
    write_json,
)
from tests.providers.smart_playlist.helpers import (
    _capture_scheduled,
    _make_ai_plugin,
    _make_library_item,
)


def _make_ai_provider(
    response: str = "A mellow mix for the evening.", instance_id: str = "ai--1"
) -> MagicMock:
    """Build a mock plugin provider exposing one AI engine returning the given response."""
    provider = MagicMock(spec=PluginProvider)
    provider.instance_id = instance_id
    provider.ai_query = AsyncMock(return_value=response)
    provider.get_ai_engines = AsyncMock(
        return_value=[AIEngine(id="engine", name=instance_id, provider=provider)]
    )
    return provider


@pytest.mark.asyncio
async def test_generate_ai_description_uses_provider(tmp_path: Any) -> None:
    """When enabled and a provider is available, the AI response is returned."""
    ai_provider = _make_ai_provider("Chill evening vibes.")
    plugin = _make_ai_plugin(tmp_path, ai_enabled=True, ai_provider=ai_provider)

    rules = SmartPlaylistRules(favorites_only=True)
    result = await plugin._generate_ai_description("Evening Chill", rules)

    assert result == "Chill evening vibes."
    ai_provider.ai_query.assert_awaited_once()
    prompt = ai_provider.ai_query.await_args.args[0]
    assert "Evening Chill" in prompt
    assert "Favorites only" in prompt


@pytest.mark.asyncio
async def test_generate_ai_description_includes_locale(tmp_path: Any) -> None:
    """The configured locale is passed to the provider so it answers in that language."""
    ai_provider = _make_ai_provider("Een rustige mix voor de avond.")
    plugin = _make_ai_plugin(tmp_path, ai_enabled=True, ai_provider=ai_provider)
    cast("Any", plugin.mass).metadata.locale = "nl_NL"

    await plugin._generate_ai_description("Avond Chill", SmartPlaylistRules(favorites_only=True))

    prompt = ai_provider.ai_query.await_args.args[0]
    assert "nl_NL" in prompt


@pytest.mark.asyncio
async def test_generate_ai_description_disabled_returns_none(tmp_path: Any) -> None:
    """With the toggle off, the AI provider is never called."""
    ai_provider = _make_ai_provider()
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False, ai_provider=ai_provider)

    result = await plugin._generate_ai_description("X", SmartPlaylistRules())

    assert result is None
    ai_provider.ai_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_ai_description_no_provider_returns_none(tmp_path: Any) -> None:
    """With no AI_QUERY provider available, None is returned."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=True, ai_provider=None)

    result = await plugin._generate_ai_description("X", SmartPlaylistRules())

    assert result is None
    cast("Any", plugin.mass).get_providers_supporting_feature.assert_called_once_with(
        ProviderFeature.AI_QUERY, priority=(ProviderType.PLUGIN,)
    )


@pytest.mark.asyncio
async def test_generate_ai_description_provider_error_returns_none(tmp_path: Any) -> None:
    """A failing AI provider falls back to None instead of raising."""
    ai_provider = _make_ai_provider()
    ai_provider.ai_query = AsyncMock(side_effect=ProviderUnavailableError("AI unavailable"))
    plugin = _make_ai_plugin(tmp_path, ai_enabled=True, ai_provider=ai_provider)

    result = await plugin._generate_ai_description("X", SmartPlaylistRules(favorites_only=True))

    assert result is None


@pytest.mark.asyncio
async def test_generate_ai_description_stalled_provider_returns_none(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A stalled AI provider gives up instead of leaving the task pending forever."""
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.AI_QUERY_TIMEOUT_SECONDS", 0.01
    )

    async def _answers_too_late(*_args: Any, **_kwargs: Any) -> str:
        await asyncio.sleep(5)
        return "A mellow mix for the evening."

    ai_provider = _make_ai_provider()
    ai_provider.ai_query = AsyncMock(side_effect=_answers_too_late)
    plugin = _make_ai_plugin(tmp_path, ai_enabled=True, ai_provider=ai_provider)
    caplog.set_level(logging.DEBUG, logger=plugin.logger.name)

    result = await plugin._generate_ai_description("X", SmartPlaylistRules(favorites_only=True))

    assert result is None
    assert "no response within" in caplog.text


@pytest.mark.asyncio
async def test_generate_ai_description_reports_a_provider_side_timeout_as_a_failure(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A timeout raised by the provider itself is not reported as our own cap."""
    ai_provider = _make_ai_provider()
    ai_provider.ai_query = AsyncMock(side_effect=TimeoutError)
    plugin = _make_ai_plugin(tmp_path, ai_enabled=True, ai_provider=ai_provider)
    caplog.set_level(logging.DEBUG, logger=plugin.logger.name)

    result = await plugin._generate_ai_description("X", SmartPlaylistRules(favorites_only=True))

    assert result is None
    assert "no response within" not in caplog.text


@pytest.mark.asyncio
async def test_generate_ai_description_stays_on_the_configured_engine(tmp_path: Any) -> None:
    """A failing selection yields no description instead of asking another engine."""
    failing = _make_ai_provider(instance_id="ai--bad")
    failing.ai_query = AsyncMock(side_effect=ProviderUnavailableError("AI unavailable"))
    other = _make_ai_provider("Second provider result.", instance_id="ai--good")
    plugin = _make_ai_plugin(tmp_path, ai_enabled=True, ai_engine="ai--bad/engine")
    cast("Any", plugin.mass).get_providers_supporting_feature = MagicMock(
        return_value=[failing, other]
    )

    result = await plugin._generate_ai_description("X", SmartPlaylistRules(favorites_only=True))

    assert result is None
    failing.ai_query.assert_awaited_once()
    other.ai_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_without_a_selection_the_default_engine_is_used(tmp_path: Any) -> None:
    """An instance without a selection of its own uses the default engine, stored nowhere else."""
    ai_provider = _make_ai_provider("Chill evening vibes.")
    plugin = _make_ai_plugin(tmp_path, ai_provider=ai_provider, ai_engine="")
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    mass.config.get_raw_core_config_value.return_value = None

    assert (
        await plugin._generate_ai_description("Evening Chill", SmartPlaylistRules())
        == "Chill evening vibes."
    )

    # the engine is adopted as the default, the provider keeps following it
    mass.config.set_raw_core_config_value.assert_called_once_with(
        "ai", "text_engine", "ai--1/engine"
    )
    mass.config.set_raw_provider_config_value.assert_not_called()


@pytest.mark.asyncio
async def test_disabled_toggle_does_not_schedule_refresh(tmp_path: Any) -> None:
    """With the toggle off, creating a playlist schedules no background AI refresh."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    mass.music.playlists.add_item_to_library = AsyncMock(return_value=MagicMock())
    scheduled: list[str] = []
    mass.create_task = MagicMock(side_effect=_capture_scheduled(scheduled))

    await plugin.create_smart_playlist("Evening Chill", {"favorites_only": True})

    assert scheduled == []


@pytest.mark.asyncio
async def test_generate_ai_description_blank_response_returns_none(tmp_path: Any) -> None:
    """A blank/whitespace AI response is treated as no description."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=True, ai_provider=_make_ai_provider("   "))

    result = await plugin._generate_ai_description("X", SmartPlaylistRules(favorites_only=True))

    assert result is None


@pytest.mark.asyncio
async def test_generate_ai_description_oversized_response_returns_none(tmp_path: Any) -> None:
    """A reply beyond the size cap is discarded."""
    oversized = "x" * (MAX_AI_DESCRIPTION_BYTES + 1)
    plugin = _make_ai_plugin(tmp_path, ai_enabled=True, ai_provider=_make_ai_provider(oversized))

    result = await plugin._generate_ai_description("X", SmartPlaylistRules(favorites_only=True))

    assert result is None


@pytest.mark.asyncio
async def test_generate_ai_description_accepts_a_response_at_the_size_cap(tmp_path: Any) -> None:
    """A reply exactly at the size cap is still accepted."""
    at_cap = "x" * MAX_AI_DESCRIPTION_BYTES
    plugin = _make_ai_plugin(tmp_path, ai_enabled=True, ai_provider=_make_ai_provider(at_cap))

    result = await plugin._generate_ai_description("X", SmartPlaylistRules(favorites_only=True))

    assert result == at_cap


@pytest.mark.asyncio
async def test_generate_ai_description_measures_the_cap_in_bytes(tmp_path: Any) -> None:
    """The cap counts utf-8 bytes, so multibyte replies are not measured as characters."""
    # under the cap as characters, over it as utf-8 bytes
    multibyte = "あ" * (MAX_AI_DESCRIPTION_BYTES // 2)
    plugin = _make_ai_plugin(tmp_path, ai_enabled=True, ai_provider=_make_ai_provider(multibyte))

    result = await plugin._generate_ai_description("X", SmartPlaylistRules(favorites_only=True))

    assert result is None


@pytest.mark.asyncio
async def test_build_playlist_uses_stored_ai_description(tmp_path: Any) -> None:
    """_build_playlist uses the stored AI description verbatim (no prefix)."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    plugin._names_store["abc"] = "My List"
    plugin._descriptions_store["abc"] = "Hand-crafted AI summary."

    playlist = await plugin._build_playlist("abc", SmartPlaylistRules(favorites_only=True))

    assert playlist.metadata.description == "Hand-crafted AI summary."


@pytest.mark.asyncio
async def test_build_playlist_ignores_stored_description_when_disabled(tmp_path: Any) -> None:
    """With the toggle off, a stored AI description is ignored in favour of the summary."""
    plugin = _make_ai_plugin(tmp_path, ai_enabled=False)
    await plugin.handle_async_init()
    plugin._names_store["abc"] = "My List"
    plugin._descriptions_store["abc"] = "Old AI text."
    rules = SmartPlaylistRules(favorites_only=True)

    playlist = await plugin._build_playlist("abc", rules)

    assert playlist.metadata.description == f"[Smart Playlist] {rules.human_readable()}"


@pytest.mark.asyncio
async def test_build_playlist_falls_back_to_human_readable(tmp_path: Any) -> None:
    """Without a stored AI description, _build_playlist uses the mechanical summary."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    plugin._names_store["abc"] = "My List"
    rules = SmartPlaylistRules(favorites_only=True)

    playlist = await plugin._build_playlist("abc", rules)

    assert playlist.metadata.description == f"[Smart Playlist] {rules.human_readable()}"


@pytest.mark.asyncio
async def test_ai_description_persists_to_disk(tmp_path: Any) -> None:
    """A stored AI description survives a plugin reload."""
    rules_dir = tmp_path / "smart_playlists"
    rules_dir.mkdir()

    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    plugin._rules_dir = str(rules_dir)
    plugin._names_store["42"] = "Name"
    plugin._descriptions_store["42"] = "Persisted AI text."
    await plugin._save_rules("42", SmartPlaylistRules(genre_ids=[1]))

    plugin2 = _make_ai_plugin(tmp_path)
    await plugin2.handle_async_init()
    plugin2._rules_dir = str(rules_dir)
    plugin2._rules_store = {}
    plugin2._names_store = {}
    plugin2._descriptions_store = {}
    await plugin2._load_rules_from_disk()

    assert plugin2._descriptions_store.get("42") == "Persisted AI text."


@pytest.mark.asyncio
async def test_write_json_preserves_original_on_failure(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed atomic replace must leave the existing file intact, never truncated."""
    target = tmp_path / "rules.json"
    await write_json(str(target), {"value": "original"})

    def _boom(*_: Any, **__: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr("music_assistant.providers.smart_playlist.helpers.Path.replace", _boom)
    with pytest.raises(OSError, match="replace failed"):
        await write_json(str(target), {"value": "new"})

    assert json.loads(target.read_text()) == {"value": "original"}
    # The temp file must be cleaned up so it can't accumulate on repeated failures.
    assert not (tmp_path / "rules.json.tmp").exists()


@pytest.mark.asyncio
async def test_write_json_cleans_temp_on_cancellation(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation during the write must not leave a temp file behind or corrupt the original."""
    target = tmp_path / "rules.json"
    await write_json(str(target), {"value": "original"})

    def _cancel(*_: Any, **__: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr("music_assistant.providers.smart_playlist.helpers.Path.replace", _cancel)
    with pytest.raises(asyncio.CancelledError):
        await write_json(str(target), {"value": "new"})

    assert json.loads(target.read_text()) == {"value": "original"}
    assert not (tmp_path / "rules.json.tmp").exists()


@pytest.mark.asyncio
async def test_update_playlist_description_skips_when_unchanged(tmp_path: Any) -> None:
    """No library write/event when the description already matches."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    existing = MagicMock()
    existing.metadata.description = "Same text."
    mass = cast("Any", plugin.mass)
    mass.music.playlists.get_library_item = AsyncMock(return_value=existing)
    mass.music.playlists.update_item_in_library = AsyncMock()

    await plugin._update_playlist_description(7, "Same text.")

    mass.music.playlists.update_item_in_library.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_playlist_description_writes_when_changed(tmp_path: Any) -> None:
    """The library item is rewritten only when the description actually differs."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    existing = Playlist(
        item_id="1",
        provider="library",
        name="P",
        provider_mappings={
            ProviderMapping(item_id="1", provider_domain="library", provider_instance="library")
        },
    )
    existing.metadata = MediaItemMetadata(description="Old text.")
    mass = cast("Any", plugin.mass)
    mass.music.playlists.get_library_item = AsyncMock(return_value=existing)
    mass.music.playlists.update_item_in_library = AsyncMock()

    await plugin._update_playlist_description(7, "New text.")

    mass.music.playlists.update_item_in_library.assert_awaited_once()
    written = mass.music.playlists.update_item_in_library.await_args.args[1]
    assert written.metadata.description == "New text."


@pytest.mark.asyncio
async def test_create_smart_playlist_schedules_ai_generation(tmp_path: Any) -> None:
    """Creating a smart playlist schedules background AI description generation."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    mass.music.playlists.add_item_to_library = AsyncMock(return_value=MagicMock())
    scheduled: list[str] = []
    mass.create_task = MagicMock(side_effect=_capture_scheduled(scheduled))

    await plugin.create_smart_playlist("Evening Chill", {"favorites_only": True})

    assert scheduled == ["_refresh_ai_description"]
    # Deduped per playlist so rapid calls don't run concurrent refreshes.
    kwargs = mass.create_task.call_args.kwargs
    assert kwargs["task_id"].startswith("smart_playlist_ai_desc_")
    assert kwargs["abort_existing"] is True


@pytest.mark.asyncio
async def test_update_rules_drops_stale_and_schedules_regeneration(tmp_path: Any) -> None:
    """Updating rules clears the stale AI description, sets the fallback, and regenerates."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    plugin._rules_store["abc"] = SmartPlaylistRules(favorites_only=True)
    plugin._names_store["abc"] = "Name"
    plugin._descriptions_store["abc"] = "Stale AI text."
    mass = cast("Any", plugin.mass)
    scheduled: list[str] = []
    mass.create_task = MagicMock(side_effect=_capture_scheduled(scheduled))
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(
        return_value=_make_library_item(plugin, "abc")
    )
    cast("Any", plugin)._update_playlist_description = AsyncMock()

    await plugin.update_smart_playlist_rules("abc", {"genre_ids": [1]})

    assert "abc" not in plugin._descriptions_store
    # The stale description must also be invalidated on disk, not just in memory, so it
    # cannot be reloaded after a restart before the background refresh runs.
    persisted = json.loads((tmp_path / "smart_playlists" / RULES_FILENAME).read_text())
    assert persisted["abc"]["ai_description"] is None
    scheduled_desc = cast("Any", plugin)._update_playlist_description.await_args.args[1]
    assert scheduled_desc.startswith("[Smart Playlist]")
    assert scheduled == ["_refresh_ai_description"]
    assert mass.create_task.call_args.kwargs == {
        "task_id": "smart_playlist_ai_desc_abc",
        "abort_existing": True,
    }


@pytest.mark.asyncio
async def test_update_rules_skips_metadata_refresh_if_unchanged(tmp_path: Any) -> None:
    """Updating rules with identical values does not trigger metadata refresh."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    initial_rules = SmartPlaylistRules(favorites_only=True, genre_ids=[1])
    plugin._rules_store["abc"] = initial_rules
    plugin._names_store["abc"] = "Name"
    mass = cast("Any", plugin.mass)
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(
        return_value=_make_library_item(plugin, "abc")
    )
    cast("Any", plugin)._update_playlist_description = AsyncMock()
    mass.create_task = MagicMock()
    mass.call_later = MagicMock()

    # Update with identical rules
    await plugin.update_smart_playlist_rules("abc", {"favorites_only": True, "genre_ids": [1]})

    # Should not trigger metadata refresh since rules didn't change
    mass.call_later.assert_not_called()


@pytest.mark.asyncio
async def test_update_rules_triggers_metadata_refresh_if_changed(tmp_path: Any) -> None:
    """Updating rules with different values triggers metadata refresh."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    initial_rules = SmartPlaylistRules(favorites_only=True)
    plugin._rules_store["abc"] = initial_rules
    plugin._names_store["abc"] = "Name"
    mass = cast("Any", plugin.mass)
    library_item = _make_library_item(plugin, "abc")
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=library_item)
    cast("Any", plugin)._update_playlist_description = AsyncMock()
    mass.create_task = MagicMock()
    mass.call_later = MagicMock()

    # Update with different rules
    await plugin.update_smart_playlist_rules("abc", {"genre_ids": [1]})

    # Should trigger metadata refresh since rules changed
    mass.call_later.assert_called_once()
    args = mass.call_later.call_args
    assert args[0][0] == 5  # delay
    assert args[0][1] == mass.metadata.update_metadata  # function
    assert args[0][2] == library_item.uri  # loaded fresh, with the new description
    assert args[1]["task_id"] == "smart_playlist_metadata_refresh_abc"
    assert args[1]["force_refresh"] is True


@pytest.mark.asyncio
async def test_refresh_ai_description_stores_and_updates(tmp_path: Any) -> None:
    """The background refresh stores the AI text and pushes it to the library item."""
    plugin = _make_ai_plugin(tmp_path, ai_provider=_make_ai_provider("Fresh AI summary."))
    await plugin.handle_async_init()
    plugin._rules_store["abc"] = SmartPlaylistRules(favorites_only=True)
    plugin._names_store["abc"] = "Name"
    cast("Any", plugin.mass).music.playlists.get_library_item_by_prov_id = AsyncMock(
        return_value=_make_library_item(plugin, "abc")
    )
    cast("Any", plugin)._update_playlist_description = AsyncMock()

    await plugin._refresh_ai_description("abc")

    assert plugin._descriptions_store["abc"] == "Fresh AI summary."
    cast("Any", plugin)._update_playlist_description.assert_awaited_once()
    assert (
        cast("Any", plugin)._update_playlist_description.await_args.args[1] == "Fresh AI summary."
    )


@pytest.mark.asyncio
async def test_refresh_ai_description_no_provider_uses_fallback(tmp_path: Any) -> None:
    """With no AI available, the refresh drops any stale text and writes the fallback."""
    plugin = _make_ai_plugin(tmp_path, ai_provider=None)
    await plugin.handle_async_init()
    rules = SmartPlaylistRules(favorites_only=True)
    plugin._rules_store["abc"] = rules
    plugin._names_store["abc"] = "Name"
    plugin._descriptions_store["abc"] = "Stale."
    cast("Any", plugin.mass).music.playlists.get_library_item_by_prov_id = AsyncMock(
        return_value=_make_library_item(plugin, "abc")
    )
    cast("Any", plugin)._update_playlist_description = AsyncMock()

    await plugin._refresh_ai_description("abc")

    assert "abc" not in plugin._descriptions_store
    written = cast("Any", plugin)._update_playlist_description.await_args.args[1]
    assert written == f"[Smart Playlist] {rules.human_readable()}"


@pytest.mark.asyncio
async def test_refresh_ai_description_oversized_reply_uses_fallback(tmp_path: Any) -> None:
    """An oversized reply drops the stored text and writes the fallback."""
    oversized = "x" * (MAX_AI_DESCRIPTION_BYTES + 1)
    plugin = _make_ai_plugin(tmp_path, ai_provider=_make_ai_provider(oversized))
    await plugin.handle_async_init()
    rules = SmartPlaylistRules(favorites_only=True)
    plugin._rules_store["abc"] = rules
    plugin._names_store["abc"] = "Name"
    plugin._descriptions_store["abc"] = "Good text."
    cast("Any", plugin.mass).music.playlists.get_library_item_by_prov_id = AsyncMock(
        return_value=_make_library_item(plugin, "abc")
    )
    cast("Any", plugin)._update_playlist_description = AsyncMock()

    await plugin._refresh_ai_description("abc")

    assert "abc" not in plugin._descriptions_store
    written = cast("Any", plugin)._update_playlist_description.await_args.args[1]
    assert written == f"[Smart Playlist] {rules.human_readable()}"


@pytest.mark.asyncio
@pytest.mark.parametrize("contents", ["{", "[]", '{"broken": {"rules": null}}'])
async def test_load_malformed_rules_logs_failure(
    tmp_path: Any, caplog: pytest.LogCaptureFixture, contents: str
) -> None:
    """Malformed persisted rules are logged without preventing initialization."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    (tmp_path / "smart_playlists" / RULES_FILENAME).write_text(contents, encoding="utf-8")

    await plugin._load_rules_from_disk()

    assert not plugin._rules_store
    assert any("rules" in record.message for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_rules",
    [None, {"genre_ids": ["abc"]}],
    ids=["not-an-object", "invalid-rule-value"],
)
async def test_load_rules_skips_invalid_entry(
    tmp_path: Any, caplog: pytest.LogCaptureFixture, invalid_rules: Any
) -> None:
    """Keep valid playlists on either side of an invalid entry."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    rules = SmartPlaylistRules(favorites_only=True)
    await write_json(
        str(tmp_path / "smart_playlists" / RULES_FILENAME),
        {
            "first": {"rules": rules.to_dict()},
            "broken": {"rules": invalid_rules, "name": "Broken", "ai_description": "Discard me"},
            "last": {
                "rules": rules.to_dict(),
                "name": "Keep me",
                "ai_description": "Keep this too",
            },
        },
    )

    await plugin._load_rules_from_disk()

    assert plugin._rules_store == {"first": rules, "last": rules}
    assert plugin._names_store == {"first": "first", "last": "Keep me"}
    assert plugin._descriptions_store == {"last": "Keep this too"}
    assert any("broken" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_load_rules_from_disk_drops_an_unusable_description(tmp_path: Any) -> None:
    """Only a short, textual persisted description is adopted on load."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    await write_json(
        str(tmp_path / "smart_playlists" / RULES_FILENAME),
        {
            # both unusable entries come first, so an entry that raises instead of being
            # skipped would abort the load and cost the good entry below it
            "abc": {
                "name": "Name",
                "rules": SmartPlaylistRules(favorites_only=True).to_dict(),
                "ai_description": "x" * (MAX_AI_DESCRIPTION_BYTES + 1),
            },
            "def": {
                "name": "Corrupt",
                "rules": SmartPlaylistRules(favorites_only=True).to_dict(),
                "ai_description": {"not": "a string"},
            },
            "ghi": {
                "name": "Other",
                "rules": SmartPlaylistRules(favorites_only=True).to_dict(),
                "ai_description": "Short and fine.",
            },
        },
    )
    plugin._rules_store.clear()
    plugin._descriptions_store.clear()

    await plugin._load_rules_from_disk()

    assert set(plugin._rules_store) == {"abc", "def", "ghi"}
    assert "abc" not in plugin._descriptions_store
    assert "def" not in plugin._descriptions_store
    assert plugin._descriptions_store["ghi"] == "Short and fine."


@pytest.mark.asyncio
async def test_refresh_ai_description_skips_flush_when_unchanged(tmp_path: Any) -> None:
    """No rules-file flush when the stored description doesn't change (e.g. no AI provider)."""
    plugin = _make_ai_plugin(tmp_path, ai_provider=None)
    await plugin.handle_async_init()
    plugin._rules_store["abc"] = SmartPlaylistRules(favorites_only=True)
    plugin._names_store["abc"] = "Name"  # no stored description to begin with
    cast("Any", plugin)._flush_rules_to_disk = AsyncMock()
    cast("Any", plugin)._update_playlist_description = AsyncMock()
    cast("Any", plugin.mass).music.playlists.get_library_item_by_prov_id = AsyncMock(
        return_value=_make_library_item(plugin, "abc")
    )

    await plugin._refresh_ai_description("abc")

    cast("Any", plugin)._flush_rules_to_disk.assert_not_awaited()
