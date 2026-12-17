"""Tests for the Smart Playlist plugin provider."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.errors import (
    InvalidDataError,
)

from music_assistant.providers.smart_playlist import (
    SmartPlaylistProvider,
)
from music_assistant.providers.smart_playlist.helpers import (
    LOGIC_AND,
    LOGIC_OR,
    SmartPlaylistRules,
    validate_rules,
)

# ---------------------------------------------------------------------------
# SmartPlaylistRules unit tests
# ---------------------------------------------------------------------------


class TestSmartPlaylistRules:
    """Tests for the SmartPlaylistRules dataclass."""

    def test_defaults(self) -> None:
        """Rules are created with sensible defaults."""
        rules = SmartPlaylistRules()
        assert rules.genre_ids == []
        assert rules.artist_ids == []
        assert rules.album_ids == []
        assert rules.favorites_only is False
        assert rules.exclude_favorites is False
        assert rules.seed_track_uris == []
        assert rules.seed_artist_uris == []
        assert rules.seed_album_uris == []
        assert rules.seed_playlist_uris == []
        assert rules.min_popularity is None
        assert rules.logic == LOGIC_AND
        assert rules.limit == 100

    def test_selected_sources_round_trip_and_old_rules(self) -> None:
        """Selected sources survive serialization and old rules default to library mode."""
        assert SmartPlaylistRules.from_dict({}).source_uris == []
        rules = SmartPlaylistRules(source_uris=["library://playlist/7", "service://track/4"])
        assert SmartPlaylistRules.from_dict(rules.to_dict()) == rules
        with pytest.raises(InvalidDataError):
            validate_rules(
                SmartPlaylistRules(
                    source_uris=["library://playlist/7"],
                    seed_track_uris=["library://track/1"],
                )
            )

    def test_folder_sources_round_trip_and_validation(self) -> None:
        """Folder sources are additive and cannot be combined with discovery."""
        assert SmartPlaylistRules.from_dict({}).source_folder_paths == []
        rules = SmartPlaylistRules(
            source_folder_paths=["filesystem_local--abc://Books"], preserve_source_order=True
        )
        validate_rules(rules)
        assert SmartPlaylistRules.from_dict(rules.to_dict()) == rules
        rules.seed_track_uris = ["library://track/1"]
        with pytest.raises(InvalidDataError):
            validate_rules(rules)
        with pytest.raises(InvalidDataError):
            validate_rules(SmartPlaylistRules(source_folder_paths=["spotify--abc://Books"]))

    def test_preserve_source_order_round_trip(self) -> None:
        """Existing rules keep their mode and an ordered source rule survives storage."""
        assert SmartPlaylistRules.from_dict({}).preserve_source_order is False
        rules = SmartPlaylistRules(source_uris=["library://playlist/7"], preserve_source_order=True)
        validate_rules(rules)
        assert SmartPlaylistRules.from_dict(rules.to_dict()) == rules
        with pytest.raises(InvalidDataError, match="requires selected sources"):
            validate_rules(SmartPlaylistRules(preserve_source_order=True))

    @pytest.mark.parametrize("value", [None, "false", "true", 0, 1])
    def test_preserve_source_order_requires_boolean(self, value: Any) -> None:
        """Invalid order values cannot silently enable a different playback mode."""
        with pytest.raises(InvalidDataError, match="preserve_source_order"):
            SmartPlaylistRules.from_dict({"preserve_source_order": value})
        with pytest.raises(InvalidDataError, match="preserve_source_order"):
            validate_rules(SmartPlaylistRules(preserve_source_order=value))

    def test_exclude_favorites_round_trip(self) -> None:
        """The additive exclusion round-trips and defaults off for older rules."""
        original = SmartPlaylistRules(exclude_favorites=True)
        assert SmartPlaylistRules.from_dict(original.to_dict()) == original
        assert SmartPlaylistRules.from_dict({"favorites_only": False}).exclude_favorites is False
        assert "Exclude favorites" in original.human_readable()
        validate_rules(original)

    @pytest.mark.parametrize("value", [None, "false", "true", 0, 1, [], {}])
    def test_exclude_favorites_requires_boolean(self, value: Any) -> None:
        """Invalid exclusion values must not silently turn into active filters."""
        with pytest.raises(InvalidDataError, match="exclude_favorites"):
            SmartPlaylistRules.from_dict({"exclude_favorites": value})
        with pytest.raises(InvalidDataError, match="exclude_favorites"):
            validate_rules(SmartPlaylistRules(exclude_favorites=value))

    def test_conflicting_favorites_rules_rejected(self) -> None:
        """Favorites cannot be both included exclusively and excluded."""
        with pytest.raises(InvalidDataError, match="cannot both be enabled"):
            validate_rules(SmartPlaylistRules(favorites_only=True, exclude_favorites=True))

    def test_round_trip_serialization(self) -> None:
        """to_dict / from_dict round-trip preserves all fields."""
        original = SmartPlaylistRules(
            genre_ids=[1, 2, 3],
            artist_ids=[10],
            album_ids=[],
            folder_paths=["filesystem_local--abc://Rock/Classic"],
            favorites_only=True,
            seed_track_uris=["library://track/42", "library://track/43"],
            seed_artist_uris=["library://artist/7"],
            seed_album_uris=["library://album/3"],
            seed_playlist_uris=["library://playlist/9"],
            seed_names={"library://track/42": "Some Track"},
            min_popularity=50,
            logic=LOGIC_OR,
            limit=25,
        )
        recovered = SmartPlaylistRules.from_dict(original.to_dict())
        assert recovered == original

    def test_all_seed_uris_dedupes_across_lists(self) -> None:
        """all_seed_uris() returns each URI once even when duplicated across lists."""
        rules = SmartPlaylistRules(
            seed_track_uris=["a", "b"],
            seed_artist_uris=["b", "c"],
            seed_album_uris=["d"],
            seed_playlist_uris=[],
        )
        assert rules.all_seed_uris() == ["a", "b", "c", "d"]

    def test_from_dict_partial(self) -> None:
        """from_dict tolerates missing keys by using defaults."""
        rules = SmartPlaylistRules.from_dict({"favorites_only": True})
        assert rules.favorites_only is True
        assert rules.genre_ids == []
        assert rules.logic == LOGIC_AND

    def test_human_readable_folders(self) -> None:
        """human_readable only counts the folders, which may be on hidden sources."""
        rules = SmartPlaylistRules(
            folder_paths=["filesystem_local--abc://Rock/Classic", "filesystem_local--abc://"]
        )
        assert rules.human_readable() == "Folders: 2"

    @pytest.mark.parametrize("folder", ["Rock/Classic", "://Rock", "spotify--x://"])
    def test_validate_rejects_folder_without_provider(self, folder: str) -> None:
        """A folder path must name the filesystem provider instance it lives on."""
        with pytest.raises(InvalidDataError):
            validate_rules(SmartPlaylistRules(folder_paths=[folder]))
        validate_rules(SmartPlaylistRules(folder_paths=["filesystem_local--abc://Rock"]))

    def test_human_readable_no_rules(self) -> None:
        """human_readable for empty rules returns fallback message."""
        rules = SmartPlaylistRules()
        assert "No rules" in rules.human_readable()

    def test_human_readable_with_rules(self) -> None:
        """human_readable includes all active filter names."""
        rules = SmartPlaylistRules(
            genre_ids=[1],
            favorites_only=True,
            min_popularity=60,
            logic=LOGIC_AND,
        )
        summary = rules.human_readable()
        assert "Favorites only" in summary
        assert "Genre" in summary
        assert "popularity" in summary.lower()
        assert LOGIC_AND in summary

    def test_human_readable_or_logic(self) -> None:
        """human_readable uses OR as connector when logic=OR."""
        rules = SmartPlaylistRules(
            genre_ids=[1],
            artist_ids=[5],
            logic=LOGIC_OR,
        )
        assert LOGIC_OR in rules.human_readable()

    def test_from_dict_null_list_fields_treated_as_empty(self) -> None:
        """from_dict treats null for list fields as empty list."""
        rules = SmartPlaylistRules.from_dict(
            {"genre_ids": None, "artist_ids": None, "album_ids": None}
        )
        assert rules.genre_ids == []
        assert rules.artist_ids == []
        assert rules.album_ids == []

    def test_from_dict_null_dict_fields_treated_as_empty(self) -> None:
        """from_dict treats null for dict fields as empty dict."""
        rules = SmartPlaylistRules.from_dict(
            {"genre_names": None, "artist_names": None, "album_names": None}
        )
        assert rules.genre_names == {}
        assert rules.artist_names == {}
        assert rules.album_names == {}

    def test_from_dict_non_numeric_id_raises(self) -> None:
        """from_dict raises InvalidDataError for non-numeric ids."""
        with pytest.raises(InvalidDataError):
            SmartPlaylistRules.from_dict({"genre_ids": ["abc"]})

    def test_from_dict_wrong_type_for_names_dict_raises(self) -> None:
        """from_dict raises InvalidDataError when a names field is not a dict."""
        with pytest.raises(InvalidDataError):
            SmartPlaylistRules.from_dict({"genre_names": "invalid"})

    def test_from_dict_excluded_null_fields_treated_as_empty(self) -> None:
        """from_dict treats null for excluded_* fields as empty."""
        rules = SmartPlaylistRules.from_dict(
            {
                "excluded_artist_ids": None,
                "excluded_album_ids": None,
                "excluded_track_uris": None,
                "excluded_artist_names": None,
                "excluded_album_names": None,
            }
        )
        assert rules.excluded_artist_ids == []
        assert rules.excluded_album_ids == []
        assert rules.excluded_track_uris == []
        assert rules.excluded_artist_names == {}
        assert rules.excluded_album_names == {}

    def test_duration_fields_round_trip(self) -> None:
        """min_duration and max_duration survive serialization."""
        original = SmartPlaylistRules(min_duration=180, max_duration=600)
        recovered = SmartPlaylistRules.from_dict(original.to_dict())
        assert recovered.min_duration == 180
        assert recovered.max_duration == 600

    def test_last_played_field_round_trip(self) -> None:
        """last_played_before_value and last_played_before_unit survive serialization."""
        original = SmartPlaylistRules(last_played_before_value=30, last_played_before_unit="days")
        recovered = SmartPlaylistRules.from_dict(original.to_dict())
        assert recovered.last_played_before_value == 30
        assert recovered.last_played_before_unit == "days"

    def test_from_dict_null_duration_fields_treated_as_none(self) -> None:
        """from_dict treats null for duration and last_played fields as None."""
        rules = SmartPlaylistRules.from_dict(
            {
                "min_duration": None,
                "max_duration": None,
                "last_played_before_value": None,
                "last_played_before_unit": None,
            }
        )
        assert rules.min_duration is None
        assert rules.max_duration is None
        assert rules.last_played_before_value is None
        assert rules.last_played_before_unit is None


# ---------------------------------------------------------------------------
# Plugin validation tests
# ---------------------------------------------------------------------------


class TestRuleValidation:
    """Tests for _validate_rules inside the plugin."""

    def _make_plugin(self) -> SmartPlaylistProvider:
        """Create a SmartPlaylistProvider with mocked mass."""
        mass = MagicMock()
        manifest = MagicMock()
        manifest.domain = "smart_playlist"
        config = MagicMock()
        config.get_value.return_value = "GLOBAL"
        return SmartPlaylistProvider(mass, manifest, config, set())

    def test_valid_rules_pass(self) -> None:
        """Valid rules do not raise."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(logic=LOGIC_AND, limit=50)
        plugin._validate_rules(rules)  # should not raise

    def test_invalid_logic_raises(self) -> None:
        """Unknown logic operator raises InvalidDataError."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(logic="XOR")
        with pytest.raises(InvalidDataError, match="logic"):
            plugin._validate_rules(rules)

    def test_limit_out_of_range_raises(self) -> None:
        """Limit outside 1-2000 raises InvalidDataError."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(limit=0)
        with pytest.raises(InvalidDataError, match="limit"):
            plugin._validate_rules(rules)

        rules_too_high = SmartPlaylistRules(limit=9999)
        with pytest.raises(InvalidDataError, match="limit"):
            plugin._validate_rules(rules_too_high)

    def test_popularity_out_of_range_raises(self) -> None:
        """min_popularity outside 0-100 raises InvalidDataError."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(min_popularity=150)
        with pytest.raises(InvalidDataError, match="popularity"):
            plugin._validate_rules(rules)

    def test_too_many_seeds_raises(self) -> None:
        """More than MAX_SEEDS combined seeds raises InvalidDataError."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(
            seed_track_uris=[f"library://track/{i}" for i in range(6)],
            seed_artist_uris=[f"library://artist/{i}" for i in range(6)],
        )
        with pytest.raises(InvalidDataError, match="Too many seeds"):
            plugin._validate_rules(rules)

    @pytest.mark.parametrize(
        ("rules", "field"),
        [
            pytest.param(SmartPlaylistRules(min_duration=-10), "min_duration", id="minimum"),
            pytest.param(SmartPlaylistRules(max_duration=-5), "max_duration", id="maximum"),
        ],
    )
    def test_negative_duration_raises(self, rules: SmartPlaylistRules, field: str) -> None:
        """Negative duration bounds raise InvalidDataError."""
        plugin = self._make_plugin()
        with pytest.raises(InvalidDataError, match=field):
            plugin._validate_rules(rules)

    def test_min_duration_greater_than_max_raises(self) -> None:
        """min_duration > max_duration raises InvalidDataError."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(min_duration=600, max_duration=300)
        with pytest.raises(InvalidDataError, match=r"min_duration.*max_duration"):
            plugin._validate_rules(rules)

    def test_valid_duration_and_last_played_pass(self) -> None:
        """Valid duration and last_played values do not raise."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(
            min_duration=180,
            max_duration=600,
            last_played_before_value=30,
            last_played_before_unit="days",
        )
        plugin._validate_rules(rules)  # should not raise

    @pytest.mark.parametrize(
        ("value", "unit", "field"),
        [
            pytest.param(0, "days", "last_played_before_value", id="zero"),
            pytest.param(10, "years", "last_played_before_unit", id="invalid-unit"),
            pytest.param(10, None, "last_played", id="missing-unit"),
            pytest.param(None, "days", "last_played", id="missing-value"),
        ],
    )
    def test_invalid_last_played_raises(
        self, value: int | None, unit: str | None, field: str
    ) -> None:
        """Reject invalid or incomplete last-played rules."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(last_played_before_value=value, last_played_before_unit=unit)
        with pytest.raises(InvalidDataError, match=field):
            plugin._validate_rules(rules)


# ---------------------------------------------------------------------------
# Persistence tests  (using tmp_path, no real MA instance needed)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rules_persist_to_disk(tmp_path: Any) -> None:
    """Rules saved to disk survive plugin reload."""
    rules_dir = tmp_path / "smart_playlists"
    rules_dir.mkdir()

    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    mass.cache.clear = AsyncMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"

    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()
    plugin._rules_dir = str(rules_dir)

    rules = SmartPlaylistRules(genre_ids=[1, 2], favorites_only=True)
    await plugin._save_rules("42", rules)

    # Simulate reload
    plugin2 = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin2.handle_async_init()
    plugin2._rules_dir = str(rules_dir)
    plugin2._rules_store = {}
    plugin2._names_store = {}
    await plugin2._load_rules_from_disk()

    assert "42" in plugin2._rules_store
    assert plugin2._rules_store["42"] == rules


@pytest.mark.asyncio
async def test_create_smart_playlist_accepts_slash_in_name(tmp_path: Any) -> None:
    """A smart playlist name may contain a slash."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    mass.music.playlists.add_item_to_library = AsyncMock(return_value=MagicMock())
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"

    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()
    plugin._save_rules = AsyncMock()  # type: ignore[method-assign]
    plugin._build_playlist = AsyncMock()  # type: ignore[method-assign]
    plugin._schedule_ai_description_refresh = MagicMock()  # type: ignore[method-assign]
    plugin.signal_provider_event = MagicMock()  # type: ignore[method-assign,misc]

    await plugin.create_smart_playlist("AC/DC Mix", {"favorites_only": True})

    assert "AC/DC Mix" in plugin._names_store.values()


# ---------------------------------------------------------------------------
# New feature tests: seed_artist, exclusions, dedup, validation, count_tracks
# ---------------------------------------------------------------------------


class TestNewValidation:
    """Validate seed and range checks."""

    def _make_plugin(self) -> SmartPlaylistProvider:
        mass = MagicMock()
        manifest = MagicMock()
        manifest.domain = "smart_playlist"
        config = MagicMock()
        config.get_value.return_value = "GLOBAL"
        return SmartPlaylistProvider(mass, manifest, config, set())

    def test_mixed_seeds_within_cap_passes(self) -> None:
        """A mix of seed types under the cap validates."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(
            seed_track_uris=["library://track/1", "library://track/2"],
            seed_artist_uris=["library://artist/3"],
            seed_album_uris=["library://album/4"],
            seed_playlist_uris=["library://playlist/5"],
        )
        plugin._validate_rules(rules)  # should not raise


class TestSmartPlaylistRulesAlbumType:
    """Tests for album_types / excluded_album_types fields on SmartPlaylistRules."""

    def test_album_types_defaults_to_empty(self) -> None:
        """album_types and excluded_album_types default to empty lists."""
        rules = SmartPlaylistRules()
        assert rules.album_types == []
        assert rules.excluded_album_types == []

    def test_album_types_round_trip(self) -> None:
        """album_types / excluded_album_types survive a to_dict / from_dict round-trip."""
        rules = SmartPlaylistRules(
            album_types=["album", "ep"],
            excluded_album_types=["single", "compilation"],
        )
        recovered = SmartPlaylistRules.from_dict(rules.to_dict())
        assert recovered.album_types == ["album", "ep"]
        assert recovered.excluded_album_types == ["single", "compilation"]

    def test_old_json_without_album_types_loads_cleanly(self) -> None:
        """Rules JSON without album_types fields deserializes with empty defaults."""
        rules = SmartPlaylistRules.from_dict({"limit": 50, "favorites_only": True})
        assert rules.album_types == []
        assert rules.excluded_album_types == []

    def test_human_readable_includes_album_types(self) -> None:
        """human_readable mentions album_types when set."""
        rules = SmartPlaylistRules(album_types=["album", "ep"])
        summary = rules.human_readable()
        assert "album" in summary
        assert "ep" in summary

    def test_human_readable_includes_excluded_album_types(self) -> None:
        """human_readable mentions excluded_album_types when set."""
        rules = SmartPlaylistRules(excluded_album_types=["single"])
        assert "single" in rules.human_readable()


class TestAlbumTypeValidation:
    """Tests for album_type validation in validate_rules."""

    def _make_plugin(self) -> SmartPlaylistProvider:
        mass = MagicMock()
        manifest = MagicMock()
        manifest.domain = "smart_playlist"
        config = MagicMock()
        config.get_value.return_value = "GLOBAL"
        return SmartPlaylistProvider(mass, manifest, config, set())

    def test_valid_album_types_pass(self) -> None:
        """All AlbumType values are valid."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(
            album_types=["album", "single", "ep", "live", "soundtrack", "compilation"]
        )
        plugin._validate_rules(rules)  # must not raise

    def test_invalid_album_type_raises(self) -> None:
        """Unknown album_type value raises InvalidDataError."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(album_types=["not_a_real_type"])
        with pytest.raises(InvalidDataError, match="album_types"):
            plugin._validate_rules(rules)

    def test_invalid_excluded_album_type_raises(self) -> None:
        """Unknown excluded_album_type value raises InvalidDataError."""
        plugin = self._make_plugin()
        rules = SmartPlaylistRules(excluded_album_types=["bogus"])
        with pytest.raises(InvalidDataError, match="excluded_album_types"):
            plugin._validate_rules(rules)
