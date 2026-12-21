"""Unit tests for AI Radio host normalization and persistence."""

from __future__ import annotations

import asyncio
import json
import logging
from copy import deepcopy
from typing import Any

import pytest
from music_assistant_models.errors import InvalidDataError

from music_assistant.providers.ai_radio.constants import (
    DEFAULT_LLM_INSTRUCTIONS,
    EVENT_HOSTS_UPDATED,
)
from music_assistant.providers.ai_radio.hosts import (
    PRESET_HOSTS,
    AIRadioHostsMixin,
    _compile_preset_host,
    _preset_content_hash,
)
from music_assistant.providers.ai_radio.storage import AIRadioStorageMixin

from .events import ProviderEventRecorder


class DummyHosts(ProviderEventRecorder, AIRadioHostsMixin, AIRadioStorageMixin):
    """Minimal harness combining host and storage helpers."""

    def __init__(self) -> None:
        """Initialize dummy mixin state."""
        self.logger = logging.getLogger(__name__)
        self._sections: dict[str, dict[str, Any]] = {}
        self._stations: dict[str, dict[str, Any]] = {}
        self._hosts: dict[str, dict[str, Any]] = {}


def _section(section_id: str, section_type: str = "ai_text") -> dict[str, Any]:
    return {"id": section_id, "name": section_id, "type": section_type, "prompt": "Prompt"}


def _host(section_ids: list[str]) -> dict[str, Any]:
    return {
        "id": "rick",
        "name": "Rick",
        "instructions": "Laid-back evening host.",
        "tts_engine": "",
        "section_ids": section_ids,
        "section_order": [
            {"when": "between_songs", "flow": [{"MUST": section_ids[0]}]},
        ],
    }


def test_normalize_host_returns_known_schema() -> None:
    """Normalize a valid host payload to the known schema."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    normalized = dummy._normalize_host(_host(["Song_Transition"]))
    assert normalized["id"] == "rick"
    assert normalized["name"] == "Rick"
    assert normalized["instructions"] == "Laid-back evening host."
    assert normalized["tts_engine"] == ""
    assert normalized["section_ids"] == ["Song_Transition"]
    assert normalized["merge_section_id"] == ""


def test_normalize_host_defaults_empty_instructions() -> None:
    """Fall back to the default instructions when the payload's are blank."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    payload["instructions"] = "   "
    normalized = dummy._normalize_host(payload)
    assert normalized["instructions"] == DEFAULT_LLM_INSTRUCTIONS


def test_normalize_host_requires_name() -> None:
    """Reject hosts with a blank name."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    payload["name"] = " "
    with pytest.raises(InvalidDataError):
        dummy._normalize_host(payload)


def test_normalize_host_persists_language() -> None:
    """Persist a host's language override through normalization."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    payload["language"] = "nl_NL"
    normalized = dummy._normalize_host(payload)
    assert normalized["language"] == "nl_NL"


def test_normalize_host_defaults_missing_language_to_empty() -> None:
    """Normalize a host with no 'language' key at all, for backwards compatibility."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    assert "language" not in payload
    normalized = dummy._normalize_host(payload)
    assert normalized["language"] == ""


def test_normalize_host_strips_whitespace_only_language_to_empty() -> None:
    """Treat a whitespace-only language as 'follow the server locale'."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    payload["language"] = "   "
    normalized = dummy._normalize_host(payload)
    assert normalized["language"] == ""


def test_normalize_host_persists_options() -> None:
    """Persist a host's TTS options through normalization."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    payload["options"] = {"voice": "en_US-lessac-medium", "length_scale": 1.2}
    normalized = dummy._normalize_host(payload)
    assert normalized["options"] == {"voice": "en_US-lessac-medium", "length_scale": 1.2}


def test_normalize_host_defaults_missing_options_to_empty_dict() -> None:
    """Normalize a host with no 'options' key at all, for backwards compatibility."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    assert "options" not in payload
    normalized = dummy._normalize_host(payload)
    assert normalized["options"] == {}


def test_normalize_host_ignores_non_dict_options() -> None:
    """Fall back to an empty dict when 'options' is not a mapping."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    payload["options"] = "not-a-dict"
    normalized = dummy._normalize_host(payload)
    assert normalized["options"] == {}


def test_normalize_host_keeps_option_value_types() -> None:
    """Keep option values as they came in, e.g. a float stays a float."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    payload["options"] = {"length_scale": 1.2, "speed": 3}
    normalized = dummy._normalize_host(payload)
    assert normalized["options"]["length_scale"] == 1.2
    assert isinstance(normalized["options"]["length_scale"], float)
    assert normalized["options"]["speed"] == 3
    assert isinstance(normalized["options"]["speed"], int)


def test_normalize_host_rejects_unknown_section_reference() -> None:
    """Reject hosts that reference shared sections that do not exist."""
    dummy = DummyHosts()
    dummy._sections = {}
    with pytest.raises(InvalidDataError):
        dummy._normalize_host(_host(["Missing_Section"]))


def test_normalize_host_rejects_non_meta_merge_section() -> None:
    """Reject merge sections that do not point to an ai_meta section."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    payload["merge_section_id"] = "Song_Transition"
    with pytest.raises(InvalidDataError):
        dummy._normalize_host(payload)


def test_normalize_host_rejects_non_numeric_optional_chance() -> None:
    """Reject OPTIONAL flow entries with non-numeric chance values."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    payload["section_order"] = [
        {
            "when": "between_songs",
            "flow": [
                {
                    "OPTIONAL": {
                        "section": "Song_Transition",
                        "chance": "invalid",
                    }
                }
            ],
        }
    ]
    with pytest.raises(InvalidDataError, match="OPTIONAL chance must be numeric"):
        dummy._normalize_host(payload)


def test_normalize_host_rejects_non_numeric_alternative_weight() -> None:
    """Reject ALTERNATIVE choices with non-numeric weight values."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    payload = _host(["Song_Transition"])
    payload["section_order"] = [
        {
            "when": "between_songs",
            "flow": [
                {
                    "ALTERNATIVE": {
                        "choices": [{"section": "Song_Transition", "weight": "not-a-number"}]
                    }
                }
            ],
        }
    ]
    with pytest.raises(InvalidDataError, match="weight"):
        dummy._normalize_host(payload)


def test_default_host_template_is_normalizable() -> None:
    """Ensure the built-in host template passes normalization."""
    dummy = DummyHosts()
    defaults = dummy._default_sections_template()
    dummy._sections = {item["id"]: item for item in defaults}
    template = dummy._default_host_template()
    normalized = dummy._normalize_host(template)
    assert normalized["merge_section_id"] == "Between_Songs_Smoother"


def test_write_and_load_hosts_round_trips_normalized_host(tmp_path: Any) -> None:
    """Round trip a normalized host through write and load."""
    sections = {"Song_Transition": _section("Song_Transition")}
    hosts_file = tmp_path / "hosts.json"

    writer = DummyHosts()
    writer._sections = sections
    writer._hosts_file = hosts_file
    normalized = writer._normalize_host(_host(["Song_Transition"]))
    writer._hosts = {normalized["id"]: normalized}

    asyncio.run(writer._write_hosts())

    reader = DummyHosts()
    reader._sections = sections
    reader._hosts_file = hosts_file

    asyncio.run(reader._load_hosts())

    assert reader._hosts == {normalized["id"]: normalized}


def test_load_hosts_recovers_from_invalid_json(tmp_path: Any) -> None:
    """Continue with no hosts when the hosts file is not valid JSON."""
    hosts_file = tmp_path / "hosts.json"
    hosts_file.write_text("{not valid json")

    dummy = DummyHosts()
    dummy._hosts_file = hosts_file

    asyncio.run(dummy._load_hosts())

    assert dummy._hosts == {}
    assert hosts_file.read_text() == "{not valid json"


def _v2_station(station_id: str, name: str, instructions: str) -> dict[str, Any]:
    return {
        "id": station_id,
        "name": name,
        "source_playlist_id": "playlist-1",
        "source_playlist_provider": "library",
        "general": {"instructions": instructions},
        "section_ids": ["Song_Transition"],
        "sections": [_section("Song_Transition")],
        "section_order": [
            {"when": "between_songs", "flow": [{"MUST": "Song_Transition"}]},
        ],
        "merge_section_id": "",
    }


def test_migrate_v2_extracts_host_and_slims_station() -> None:
    """Extract a host profile out of a v2 station and slim the station in place."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    stations = [_v2_station("station_a", "Evening Chill", "Laid-back host.")]
    dummy._migrate_stations_v2_to_v3(stations)
    assert len(dummy._hosts) == 1
    host = next(iter(dummy._hosts.values()))
    assert host["instructions"] == "Laid-back host."
    assert host["section_ids"] == ["Song_Transition"]
    assert stations[0]["host_id"] == host["id"]
    assert "section_order" not in stations[0]
    assert "general" not in stations[0]


def test_migrate_v2_dedupes_identical_hosts() -> None:
    """Reuse the same host for stations that share the same persona fingerprint."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    stations = [
        _v2_station("station_a", "Morning", "Same persona."),
        _v2_station("station_b", "Evening", "Same persona."),
    ]
    dummy._migrate_stations_v2_to_v3(stations)
    assert len(dummy._hosts) == 1
    assert stations[0]["host_id"] == stations[1]["host_id"]


def test_migrate_v2_keeps_distinct_hosts_apart() -> None:
    """Create separate hosts for stations with distinct personas."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    stations = [
        _v2_station("station_a", "Morning", "Persona A."),
        _v2_station("station_b", "Evening", "Persona B."),
    ]
    dummy._migrate_stations_v2_to_v3(stations)
    assert len(dummy._hosts) == 2
    assert stations[0]["host_id"] != stations[1]["host_id"]


def test_migrate_v2_renames_host_on_slug_collision() -> None:
    """Rename the second host's slug when two distinct personas share the same name."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    stations = [
        _v2_station("station_a", "Same Name", "Persona A."),
        _v2_station("station_b", "Same Name", "Persona B."),
    ]
    dummy._migrate_stations_v2_to_v3(stations)
    assert len(dummy._hosts) == 2
    assert stations[0]["host_id"] != stations[1]["host_id"]
    assert "same_name_host" in dummy._hosts
    renamed_ids = set(dummy._hosts) - {"same_name_host"}
    assert len(renamed_ids) == 1
    assert next(iter(renamed_ids)).startswith("same_name_host_")


def test_load_stations_skips_station_that_fails_host_migration(tmp_path: Any) -> None:
    """Isolate one station's migration failure so the rest of the file still loads."""
    good_station = _v2_station("station_a", "Morning", "Persona A.")
    bad_station = _v2_station("station_b", "Evening", "Persona B.")
    # non-numeric OPTIONAL.chance makes _normalize_host raise during migration
    bad_station["section_order"] = [
        {
            "when": "between_songs",
            "flow": [{"OPTIONAL": {"section": "Song_Transition", "chance": "invalid"}}],
        }
    ]
    stations_file = tmp_path / "stations.json"
    stations_file.write_text(json.dumps({"version": 2, "stations": [good_station, bad_station]}))

    dummy = DummyHosts()
    dummy._stations_file = stations_file
    dummy._sections_file = tmp_path / "sections.json"
    dummy._hosts_file = tmp_path / "hosts.json"
    dummy._sections = {"Song_Transition": _section("Song_Transition")}

    asyncio.run(dummy._load_stations())

    assert len(dummy._hosts) == 1
    assert len(dummy._stations) == 1
    assert next(iter(dummy._stations.values()))["name"] == "Morning"


def test_load_stations_migrates_v2_file_on_disk(tmp_path: Any) -> None:
    """
    Round-trip a v2 stations file through _load_stations.

    Covers: hosts extracted from embedded personas, stations normalized to v3
    in memory, hosts.json and stations.json written, embedded sections
    without a matching section_ids list (fallback derivation) upserted into
    _sections, and stations.json rewritten exactly once.
    """
    v2_station = {
        "id": "station_a",
        "name": "Evening Chill",
        "source_playlist_id": "playlist-1",
        "source_playlist_provider": "library",
        "general": {"instructions": "Laid-back host."},
        # no section_ids: forces the embedded-sections-only fallback
        "sections": [_section("Song_Transition")],
        "section_order": [
            {"when": "between_songs", "flow": [{"MUST": "Song_Transition"}]},
        ],
        "merge_section_id": "",
    }
    stations_file = tmp_path / "stations.json"
    stations_file.write_text(json.dumps({"version": 2, "stations": [v2_station]}))

    dummy = DummyHosts()
    dummy._stations_file = stations_file
    dummy._sections_file = tmp_path / "sections.json"
    dummy._hosts_file = tmp_path / "hosts.json"

    asyncio.run(dummy._load_hosts())

    write_calls = 0
    original_write_stations = dummy._write_stations

    async def _counting_write_stations() -> None:
        nonlocal write_calls
        write_calls += 1
        await original_write_stations()

    dummy._write_stations = _counting_write_stations  # type: ignore[method-assign]

    asyncio.run(dummy._load_stations())

    assert write_calls == 1
    assert len(dummy._hosts) == 1
    assert "Song_Transition" in dummy._sections

    host = next(iter(dummy._hosts.values()))
    assert host["instructions"] == "Laid-back host."
    assert host["section_ids"] == ["Song_Transition"]

    station = next(iter(dummy._stations.values()))
    assert station["host_id"] == host["id"]
    for legacy_key in ("general", "sections", "section_ids", "section_order", "merge_section_id"):
        assert legacy_key not in station

    assert dummy._hosts_file.exists()
    hosts_payload = json.loads(dummy._hosts_file.read_text())
    assert hosts_payload["hosts"][0]["instructions"] == "Laid-back host."

    stations_payload = json.loads(stations_file.read_text())
    assert stations_payload["version"] == 3


def _preset_dummy(tmp_path: Any) -> DummyHosts:
    """Build a host harness pointed at an empty storage dir."""
    dummy = DummyHosts()
    dummy._hosts_file = tmp_path / "hosts.json"
    dummy._stations_file = tmp_path / "stations.json"
    dummy._sections_file = tmp_path / "sections.json"
    return dummy


def test_seed_preset_hosts_seeds_four_hosts_on_fresh_install(tmp_path: Any) -> None:
    """Seed the four preset hosts with host-scoped sections and persist both files."""
    dummy = _preset_dummy(tmp_path)

    asyncio.run(dummy._seed_preset_hosts())

    assert list(dummy._hosts) == ["morning_show", "minimal_dj", "music_nerd", "party_host"]
    host = dummy._hosts["morning_show"]
    assert host["name"] == "Morning show"
    assert host["section_ids"] == [
        "morning_show_intro",
        "morning_show_transition",
        "morning_show_weather",
        "morning_show_news",
        "morning_show_sign_off",
        "morning_show_smoother",
    ]
    assert host["merge_section_id"] == "morning_show_smoother"
    assert all(section_id in dummy._sections for section_id in host["section_ids"])
    # the same segment name on two hosts must not share a section
    assert dummy._sections["minimal_dj_transition"]["constraints"] == {"max_chars": 300}
    assert dummy._sections["morning_show_transition"]["constraints"] == {"max_chars": 650}

    hosts_payload = json.loads(dummy._hosts_file.read_text())
    assert [item["id"] for item in hosts_payload["hosts"]] == [
        "minimal_dj",
        "morning_show",
        "music_nerd",
        "party_host",
    ]
    section_ids = {item["id"] for item in json.loads(dummy._sections_file.read_text())["sections"]}
    assert section_ids == set(dummy._sections)
    assert not dummy._stations_file.exists()


def test_seed_preset_hosts_skipped_for_migrated_install(tmp_path: Any) -> None:
    """Leave a pre-v3 install alone: its hosts come from the station migration."""
    dummy = _preset_dummy(tmp_path)
    dummy._stations_file.write_text(json.dumps({"version": 2, "stations": []}))

    asyncio.run(dummy._seed_preset_hosts())

    assert dummy._hosts == {}
    assert dummy._sections == {}
    assert not dummy._hosts_file.exists()


def test_seed_preset_hosts_skipped_when_hosts_file_exists(tmp_path: Any) -> None:
    """Never re-seed once a hosts file exists, even when the user emptied it."""
    dummy = _preset_dummy(tmp_path)
    dummy._hosts_file.write_text(json.dumps({"version": 1, "hosts": []}))

    asyncio.run(dummy._seed_preset_hosts())

    assert dummy._hosts == {}
    assert dummy._sections == {}


def test_preset_hosts_and_sections_are_already_normalized() -> None:
    """Ensure every seeded preset passes host and section validation untouched."""
    dummy = DummyHosts()
    for host, sections in dummy._default_preset_hosts():
        for section in sections:
            assert dummy._normalize_section(section) == section
            dummy._sections[section["id"]] = section
        assert dummy._normalize_host(host) == host


def test_morning_show_preset_section_order_matches_frontend_compiler() -> None:
    """Pin the compiled cadence of the morning show preset to the frontend's compiler output."""
    dummy = DummyHosts()
    hosts = {host["id"]: host for host, _ in dummy._default_preset_hosts()}

    assert hosts["morning_show"]["section_order"] == [
        {"when": "start_of_playlist", "flow": [{"MUST": "morning_show_intro"}]},
        {
            "when": "between_songs",
            "flow": [
                {
                    "OPTIONAL": {
                        "section": "morning_show_transition",
                        "chance": 2 / 3,
                        "guards": {
                            "min_gap_songs": 3,
                            "min_gap_minutes": 0,
                            "require_placeholders_present": [],
                        },
                    }
                },
                {
                    "OPTIONAL": {
                        "section": "morning_show_weather",
                        "chance": 1.0,
                        "guards": {
                            "min_gap_songs": 0,
                            "min_gap_minutes": 60,
                            "require_placeholders_present": ["<weather_hourly>", "<timestamp>"],
                        },
                    }
                },
                {
                    "OPTIONAL": {
                        "section": "morning_show_news",
                        "chance": 1.0,
                        "guards": {
                            "min_gap_songs": 0,
                            "min_gap_minutes": 60,
                            "require_placeholders_present": ["<timestamp>"],
                        },
                    }
                },
            ],
        },
        {"when": "end_of_playlist", "flow": [{"MUST": "morning_show_sign_off"}]},
    ]


def test_music_nerd_preset_compiles_its_recurring_segments_as_optional() -> None:
    """Compile an every-2-songs segment into a certain OPTIONAL and an occasional one by chance."""
    dummy = DummyHosts()
    hosts = {host["id"]: host for host, _ in dummy._default_preset_hosts()}

    assert hosts["music_nerd"]["section_order"] == [
        {"when": "start_of_playlist", "flow": [{"MUST": "music_nerd_intro"}]},
        {
            "when": "between_songs",
            "flow": [
                {
                    "OPTIONAL": {
                        "section": "music_nerd_artist_fact",
                        "chance": 1.0,
                        "guards": {
                            "min_gap_songs": 2,
                            "min_gap_minutes": 0,
                            "require_placeholders_present": [],
                        },
                    }
                },
                {
                    "OPTIONAL": {
                        "section": "music_nerd_transition",
                        "chance": 0.2,
                        "guards": {
                            "min_gap_songs": 1,
                            "min_gap_minutes": 0,
                            "require_placeholders_present": [],
                        },
                    }
                },
            ],
        },
    ]


def test_write_hosts_emits_a_hosts_hint(tmp_path: Any) -> None:
    """Persisting the hosts announces a refetch hint."""
    dummy = DummyHosts()
    dummy._hosts_file = tmp_path / "hosts.json"
    dummy._hosts = {"rick": {"id": "rick", "name": "Rick", "instructions": "x", "tts_engine": ""}}

    asyncio.run(dummy._write_hosts())

    assert dummy.provider_events == [{"event": EVENT_HOSTS_UPDATED}]


def _preset(host_id: str) -> Any:
    return next(preset for preset in PRESET_HOSTS if preset.host_id == host_id)


def _age_preset_copy(dummy: DummyHosts, host_id: str) -> None:
    """Rewrite a seeded copy to look like an untouched seed of an older bundle."""
    host = dummy._hosts[host_id]
    host["instructions"] = "Old instructions."
    dummy._sections[host["section_ids"][0]]["prompt"] = "Old prompt."
    host["preset_hash"] = _preset_content_hash(host, dummy._sections)


def test_seed_preset_hosts_tags_every_host(tmp_path: Any) -> None:
    """Tag each seeded host with its preset id and the hash of its stored content."""
    dummy = _preset_dummy(tmp_path)

    asyncio.run(dummy._seed_preset_hosts())

    for host in dummy._hosts.values():
        assert host["preset_id"] == host["id"]
        assert host["preset_hash"] == _preset_content_hash(host, dummy._sections)


@pytest.mark.parametrize(
    "tag",
    [
        {"preset_id": "morning_show"},
        {"preset_hash": "abc"},
        {"preset_id": " ", "preset_hash": "abc"},
    ],
)
def test_normalize_host_drops_incomplete_preset_tag(tag: dict[str, str]) -> None:
    """Emit neither preset key unless both are present and non-blank."""
    dummy = DummyHosts()
    dummy._sections = {"Song_Transition": _section("Song_Transition")}
    normalized = dummy._normalize_host({**_host(["Song_Transition"]), **tag})
    assert "preset_id" not in normalized
    assert "preset_hash" not in normalized


def test_refresh_updates_untouched_copy_of_older_bundle(tmp_path: Any) -> None:
    """Bring an untouched old copy back to the bundled wording, keeping name and voice."""
    dummy = _preset_dummy(tmp_path)
    asyncio.run(dummy._seed_preset_hosts())
    host = dummy._hosts["morning_show"]
    host.update(
        {"name": "My mornings", "tts_engine": "tts.piper", "language": "nl_NL", "options": {"x": 1}}
    )
    _age_preset_copy(dummy, "morning_show")
    dummy.provider_events = []

    asyncio.run(dummy._refresh_preset_hosts())

    fresh_host, fresh_sections = _compile_preset_host(_preset("morning_show"))
    host = dummy._hosts["morning_show"]
    assert host["instructions"] == fresh_host["instructions"]
    assert dummy._sections["morning_show_intro"] == fresh_sections[0]
    assert host["name"] == "My mornings"
    assert host["tts_engine"] == "tts.piper"
    assert host["language"] == "nl_NL"
    assert host["options"] == {"x": 1}
    assert host["preset_hash"] == fresh_host["preset_hash"]
    assert len(dummy.provider_events) == 2
    stored = json.loads(dummy._hosts_file.read_text())["hosts"]
    assert next(item for item in stored if item["id"] == "morning_show") == host


def test_refresh_freezes_edited_copy(tmp_path: Any) -> None:
    """Strip the preset tag from a copy the user edited and leave its content alone."""
    dummy = _preset_dummy(tmp_path)
    asyncio.run(dummy._seed_preset_hosts())
    dummy._hosts["morning_show"]["instructions"] = "My own instructions."
    dummy._sections["morning_show_intro"]["prompt"] = "My own prompt."

    asyncio.run(dummy._refresh_preset_hosts())

    host = dummy._hosts["morning_show"]
    assert "preset_id" not in host
    assert "preset_hash" not in host
    assert host["instructions"] == "My own instructions."
    assert dummy._sections["morning_show_intro"]["prompt"] == "My own prompt."


def test_refresh_updates_menu_copy_under_other_id(tmp_path: Any) -> None:
    """Refresh a copy added from the preset menu under its own host id."""
    dummy = _preset_dummy(tmp_path)
    copy_host, copy_sections = _compile_preset_host(_preset("morning_show"), "morning_show_2")
    assert copy_host["merge_section_id"] == "morning_show_2_smoother"
    for section in copy_sections:
        dummy._sections[section["id"]] = deepcopy(section)
    dummy._hosts["morning_show_2"] = deepcopy(copy_host)
    _age_preset_copy(dummy, "morning_show_2")

    asyncio.run(dummy._refresh_preset_hosts())

    host = dummy._hosts["morning_show_2"]
    assert host["instructions"] == copy_host["instructions"]
    assert dummy._sections["morning_show_2_intro"] == copy_sections[0]
    assert host["preset_hash"] == _preset_content_hash(host, dummy._sections)
    assert host["preset_id"] == "morning_show"


@pytest.mark.parametrize("still_referenced", [False, True])
def test_refresh_removes_stale_section_unless_referenced(
    tmp_path: Any, still_referenced: bool
) -> None:
    """Delete a section only the old copy used, but keep one another host still lists."""
    dummy = _preset_dummy(tmp_path)
    asyncio.run(dummy._seed_preset_hosts())
    dummy._sections["morning_show_traffic"] = _section("morning_show_traffic")
    dummy._hosts["morning_show"]["section_ids"].append("morning_show_traffic")
    if still_referenced:
        other = dummy._normalize_host(_host(["morning_show_traffic"]))
        dummy._hosts[other["id"]] = other
    _age_preset_copy(dummy, "morning_show")

    asyncio.run(dummy._refresh_preset_hosts())

    assert "morning_show_traffic" not in dummy._hosts["morning_show"]["section_ids"]
    assert ("morning_show_traffic" in dummy._sections) is still_referenced


def test_refresh_strips_unknown_preset_id(tmp_path: Any) -> None:
    """Untag a host whose preset is no longer bundled."""
    dummy = _preset_dummy(tmp_path)
    asyncio.run(dummy._seed_preset_hosts())
    dummy._hosts["morning_show"]["preset_id"] = "retired_preset"

    asyncio.run(dummy._refresh_preset_hosts())

    assert "preset_id" not in dummy._hosts["morning_show"]
    assert "preset_hash" not in dummy._hosts["morning_show"]


def test_refresh_after_fresh_seed_writes_nothing(tmp_path: Any) -> None:
    """Leave a freshly seeded install untouched."""
    dummy = _preset_dummy(tmp_path)
    asyncio.run(dummy._seed_preset_hosts())
    events_before = list(dummy.provider_events)

    asyncio.run(dummy._refresh_preset_hosts())

    assert dummy.provider_events == events_before


def _resolve_dummy(host_id: str = "morning_show") -> tuple[DummyHosts, dict[str, Any]]:
    """Return a harness holding a compiled preset copy, plus that host."""
    dummy = DummyHosts()
    host, sections = _compile_preset_host(_preset("morning_show"), host_id)
    for section in sections:
        dummy._sections[section["id"]] = section
    return dummy, host


def test_resolve_preset_tag_matches_current_bundle() -> None:
    """Tag a copy matching the bundle with the bundle's hash."""
    dummy, host = _resolve_dummy()
    bundle_hash = host["preset_hash"]
    host["preset_hash"] = "stale"

    dummy._resolve_preset_tag(host)

    assert host["preset_id"] == "morning_show"
    assert host["preset_hash"] == bundle_hash


def test_resolve_preset_tag_keeps_untouched_older_copy() -> None:
    """Keep the tag of a copy that still matches the hash it carries."""
    dummy, host = _resolve_dummy()
    host["instructions"] = "Old instructions."
    old_hash = _preset_content_hash(host, dummy._sections)
    host["preset_hash"] = old_hash

    dummy._resolve_preset_tag(host)

    assert host["preset_hash"] == old_hash


def test_resolve_preset_tag_strips_edited_copy() -> None:
    """Untag a copy that matches neither the bundle nor its carried hash."""
    dummy, host = _resolve_dummy()
    host["instructions"] = "My own instructions."

    dummy._resolve_preset_tag(host)

    assert "preset_id" not in host
    assert "preset_hash" not in host


def test_resolve_preset_tag_accepts_menu_copy_under_other_id() -> None:
    """Tag a menu copy saved under a new id, though it carries the hash from the menu."""
    dummy, host = _resolve_dummy("morning_show_2")
    bundle_hash = host["preset_hash"]
    menu_host, _ = _compile_preset_host(_preset("morning_show"))
    host["preset_hash"] = menu_host["preset_hash"]

    dummy._resolve_preset_tag(host)

    assert host["preset_id"] == "morning_show"
    assert host["preset_hash"] == bundle_hash


@pytest.mark.parametrize(
    ("guards", "expected"),
    [
        ({"max_per_60min": 1}, {"min_gap_minutes": 60}),
        ({"max_per_60min": 2}, {"min_gap_minutes": 30}),
        ({"max_per_60min": 1, "min_gap_minutes": 120}, {"min_gap_minutes": 120}),
        ({"max_per_60min": 0}, {}),
        ({"max_per_60min": "abc"}, {}),
    ],
)
def test_normalize_host_converts_max_per_60min_to_min_gap_minutes(
    guards: dict[str, Any], expected: dict[str, Any]
) -> None:
    """Turn a per hour limit into the minute gap it implies and drop the old key."""
    dummy = DummyHosts()
    dummy._sections = {"News": _section("News")}
    payload = _host(["News"])
    payload["section_order"] = [
        {
            "when": "between_songs",
            "flow": [{"OPTIONAL": {"section": "News", "chance": 1.0, "guards": guards}}],
        }
    ]

    normalized = dummy._normalize_host(payload)

    assert normalized["section_order"][0]["flow"][0]["OPTIONAL"]["guards"] == expected


def test_normalize_host_accepts_a_flow_item_whose_optional_is_not_an_object() -> None:
    """A MUST item that carries a stray OPTIONAL value still normalizes."""
    dummy = DummyHosts()
    dummy._sections = {"News": _section("News")}
    payload = _host(["News"])
    payload["section_order"] = [
        {"when": "between_songs", "flow": [{"MUST": "News", "OPTIONAL": None}]}
    ]

    normalized = dummy._normalize_host(payload)

    assert normalized["section_order"] == payload["section_order"]


def test_load_hosts_keeps_an_untouched_preset_copy_tagged_in_the_new_guard_shape(
    tmp_path: Any,
) -> None:
    """A preset copy stored with max_per_60min loads converted, still tagged, and is rewritten."""
    writer = _preset_dummy(tmp_path)
    asyncio.run(writer._seed_preset_hosts())
    host = writer._hosts["morning_show"]
    for item in host["section_order"][1]["flow"]:
        guards = item["OPTIONAL"]["guards"]
        guards["max_per_60min"] = 1 if guards.pop("min_gap_minutes") else 0
    host["preset_hash"] = _preset_content_hash(host, writer._sections)
    asyncio.run(writer._write_hosts())

    reader = _preset_dummy(tmp_path)
    reader._sections = writer._sections
    asyncio.run(reader._load_hosts())
    assert "max_per_60min" not in reader._hosts_file.read_text()
    asyncio.run(reader._refresh_preset_hosts())

    loaded = reader._hosts["morning_show"]
    assert loaded["preset_id"] == "morning_show"
    assert (
        loaded["section_order"] == _compile_preset_host(_preset("morning_show"))[0]["section_order"]
    )
