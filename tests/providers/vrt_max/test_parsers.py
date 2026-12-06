"""
Tests for the VRT payload parsers.

The provider tests mock the API client, so these cover the layer underneath it: turning
VRT's GraphQL shapes into typed objects. The payload fragments mirror what the live API
returns, including the awkward parts (missing fields, wrong types, nested season tabs).
"""

from __future__ import annotations

from typing import Any

import pytest

from music_assistant.providers.vrt_max.models import VrtChapter, VrtSeason
from music_assistant.providers.vrt_max.parsers import (
    _brand_display_name,
    _collect_presenters,
    _collect_seasons,
    _favourite_id,
    _first_meta,
    _first_node_type,
    _link,
    _parse_duration,
    _parse_episode_tile,
    _parse_header,
    _parse_iso,
    _parse_program_tile,
    _presenters_from_header,
    align_chapters_to_audio,
    sized_image_url,
    station_matches_query,
)


def _tile(**overrides: Any) -> dict[str, Any]:
    """Build an episode/program tile node as the tile lists return one."""
    node = {
        "title": "Sweet summer sundays",
        "action": {"__typename": "LinkAction", "link": "/vrtmax/luister/radio/s/show~1-2/ep/"},
        "image": {"templateUrl": "https://images.vrt.be/orig/2026/06/30/abc.jpg"},
    }
    node.update(overrides)
    return node


# --- brand names -------------------------------------------------------------------


def test_brand_display_name_maps_known_slugs() -> None:
    """A known brand slug becomes the channel's real name."""
    assert _brand_display_name("stubru") == "Studio Brussel"
    assert _brand_display_name("vrtnws") == "VRT NWS"


def test_brand_display_name_prettifies_unknown_slugs() -> None:
    """An unknown slug is prettified rather than dropped, so new channels still show."""
    assert _brand_display_name("radio-bene") == "Radio Bene"


def test_brand_display_name_rejects_non_strings() -> None:
    """A missing or non-string brand yields None."""
    assert _brand_display_name(None) is None
    assert _brand_display_name("") is None
    assert _brand_display_name(42) is None


# --- presenters --------------------------------------------------------------------


def test_presenters_from_header_drops_media_kind_and_channel() -> None:
    """The breadcrumb's media-kind label and channel name are not presenters."""
    header = {
        "secondaryMeta": [
            {"value": "radio"},
            {"value": "Radio 1"},
            {"value": "Alice Example"},
        ]
    }

    assert _presenters_from_header(header, "Radio 1") == ("Alice Example",)


def test_presenters_from_header_drops_season_counts() -> None:
    """A 'Seizoen N' entry is a season count, not a presenter."""
    header = {"secondaryMeta": [{"value": "Seizoen 3"}, {"value": "Bob"}]}

    assert _presenters_from_header(header, None) == ("Bob",)


def test_presenters_from_header_handles_missing_header() -> None:
    """A missing or malformed header yields no presenters."""
    assert _presenters_from_header(None, None) == ()
    assert _presenters_from_header({}, None) == ()


def test_collect_presenters_walks_nested_components() -> None:
    """Presenters live in a PresentersList nested two levels inside the page tabs."""
    components = [
        {
            "__typename": "ContainerNavigation",
            "items": [
                {
                    "components": [
                        {
                            "__typename": "PresentersList",
                            "presenters": [{"title": "Alice"}, {"title": "Bob"}],
                        }
                    ]
                }
            ],
        }
    ]

    assert _collect_presenters(components) == ("Alice", "Bob")


def test_collect_presenters_deduplicates() -> None:
    """A presenter listed twice appears once."""
    components = [
        {
            "__typename": "ContainerNavigation",
            "items": [
                {
                    "components": [
                        {"__typename": "PresentersList", "presenters": [{"title": "Alice"}]},
                        {"__typename": "PresentersList", "presenters": [{"title": "Alice"}]},
                    ]
                }
            ],
        }
    ]

    assert _collect_presenters(components) == ("Alice",)


# --- seasons -----------------------------------------------------------------------


def _episode_list(component_id: str, title: str | None) -> dict[str, Any]:
    """Build a PaginatedTileList holding episode tiles."""
    return {
        "__typename": "PaginatedTileList",
        "componentId": component_id,
        "title": title,
        "paginatedItems": {"edges": [{"node": {"__typename": "RadioEpisodeTile"}}]},
    }


def test_collect_seasons_finds_nested_season_tabs() -> None:
    """Multi-season podcasts nest their episode lists inside season navigation."""
    components = [
        {
            "__typename": "ContainerNavigation",
            "items": [{"components": [_episode_list("comp-s2", "Seizoen 2")]}],
        }
    ]
    seasons: list[VrtSeason] = []

    _collect_seasons(components, seasons)

    assert seasons == [VrtSeason(title="Seizoen 2", component_id="comp-s2")]


def test_collect_seasons_skips_scheduled_tabs() -> None:
    """A 'Gepland' tab holds broadcasts that have not aired and cannot be played."""
    components = [
        {
            "__typename": "ContainerNavigation",
            "items": [
                {"title": "Gepland", "components": [_episode_list("comp-future", "Gepland")]},
                {"title": "Herbeluister", "components": [_episode_list("comp-past", "S1")]},
            ],
        }
    ]
    seasons: list[VrtSeason] = []

    _collect_seasons(components, seasons)

    assert [s.component_id for s in seasons] == ["comp-past"]


def test_collect_seasons_ignores_non_episode_lists() -> None:
    """A tile list of programmes rather than episodes is not a season."""
    components = [
        {
            "__typename": "PaginatedTileList",
            "componentId": "comp-programs",
            "paginatedItems": {"edges": [{"node": {"__typename": "RadioProgramTile"}}]},
        }
    ]
    seasons: list[VrtSeason] = []

    _collect_seasons(components, seasons)

    assert seasons == []


# --- tiles -------------------------------------------------------------------------


def test_parse_program_tile() -> None:
    """A programme tile maps to page id, title, description and artwork."""
    tile = _parse_program_tile(_tile(description="A show about things"))

    assert tile is not None
    assert tile.page_id == "/vrtmax/luister/radio/s/show~1-2/ep/"
    assert tile.title == "Sweet summer sundays"
    assert tile.description == "A show about things"
    assert tile.image_url == "https://images.vrt.be/w1280hx/2026/06/30/abc.jpg"


def test_parse_program_tile_requires_a_link_and_title() -> None:
    """A tile without a usable link or title is skipped rather than half-parsed."""
    assert _parse_program_tile(_tile(action=None)) is None
    assert _parse_program_tile(_tile(title="")) is None


def test_parse_episode_tile_reads_progress_and_duration() -> None:
    """An episode tile carries the user's progress and a formatted duration."""
    episode = _parse_episode_tile(
        _tile(
            formattedDuration="1 u 5 min",
            primaryMeta=[{"value": "Zondag 9 augustus"}],
            progress={"completed": True, "progressInSeconds": 42},
        )
    )

    assert episode is not None
    assert episode.duration == 3900
    assert episode.date_label == "Zondag 9 augustus"
    assert episode.fully_played is True
    assert episode.resume_position == 42


def test_parse_episode_tile_without_progress() -> None:
    """An episode with no progress object defaults to unplayed at position zero."""
    episode = _parse_episode_tile(_tile())

    assert episode is not None
    assert episode.fully_played is False
    assert episode.resume_position == 0


# --- small helpers -----------------------------------------------------------------


def test_parse_duration_formats() -> None:
    """Durations are given as Dutch formatted strings."""
    assert _parse_duration("60 min") == 3600
    assert _parse_duration("1 u 5 min") == 3900
    assert _parse_duration("2 uur") == 7200
    assert _parse_duration("") == 0
    assert _parse_duration(None) == 0


def test_parse_iso_accepts_vrt_timestamps() -> None:
    """VRT timestamps parse, and anything else yields None rather than raising."""
    assert _parse_iso("2026-08-09T10:00:00.000Z") is not None
    assert _parse_iso("not a date") is None
    assert _parse_iso(None) is None


def test_link_reads_the_link_action() -> None:
    """The page path comes from the tile's LinkAction."""
    assert _link(_tile()) == "/vrtmax/luister/radio/s/show~1-2/ep/"
    assert _link({"action": {"__typename": "SomethingElse"}}) is None


def test_first_meta_returns_first_non_empty_value() -> None:
    """The date label is the first usable primaryMeta entry."""
    assert _first_meta([{"value": ""}, {"value": "Zondag 9 augustus"}]) == "Zondag 9 augustus"
    assert _first_meta([]) is None


def test_first_node_type_reads_the_tile_typename() -> None:
    """The tile type identifies what a paginated list holds."""
    items = {"edges": [{"node": {"__typename": "RadioProgramTile"}}]}

    assert _first_node_type(items) == "RadioProgramTile"
    assert _first_node_type({"edges": []}) is None
    assert _first_node_type(None) is None


def test_parse_header_reads_description_and_image() -> None:
    """A page header carries the rich description and the artwork."""
    description, image = _parse_header(
        {
            "richDescription": {"text": "  A show about things  "},
            "image": {"templateUrl": "https://images.vrt.be/orig/2026/06/30/abc.jpg"},
        }
    )

    assert description == "A show about things"
    assert image == "https://images.vrt.be/w1280hx/2026/06/30/abc.jpg"


def test_parse_header_handles_missing_header() -> None:
    """A missing header yields no description and no image."""
    assert _parse_header(None) == (None, None)


def test_favourite_id_only_accepts_podcast_tiles() -> None:
    """A favourite that is not a programme/podcast tile is not a library podcast."""
    node = _tile(__typename="PodcastProgramTile")
    assert _favourite_id(node) == "/vrtmax/luister/radio/s/show~1-2/ep/"
    assert _favourite_id(_tile(__typename="AudioLivestreamTile")) is None
    assert _favourite_id(None) is None


# --- aligning a broadcast tracklist to the audio that is served -----------------------


def _chapters(*starts: float) -> list[VrtChapter]:
    """Build a tracklist timed against the broadcast."""
    return [
        VrtChapter(
            position=i + 1,
            name=f"song {i + 1}",
            start=s,
            end=starts[i + 1] if i + 1 < len(starts) else None,
        )
        for i, s in enumerate(starts)
    ]


def test_align_drops_the_cut_opening_and_shifts_the_rest() -> None:
    """The opening bulletin is gone from the audio, so it leaves and the songs move back."""
    # a two hour slot served as 6938.8s of audio: 261.2s was cut from the front
    aligned = align_chapters_to_audio(_chapters(0.1, 284.7, 538.5), 7200, 6938.8)

    assert [c.name for c in aligned] == ["song 2", "song 3"]
    assert aligned[0].start == pytest.approx(23.5, abs=0.1)
    assert aligned[1].start == pytest.approx(277.3, abs=0.1)
    # positions are renumbered so the tracklist still counts from one
    assert [c.position for c in aligned] == [1, 2]


def test_align_leaves_an_uncut_episode_alone() -> None:
    """When the audio is as long as the slot nothing was removed, so nothing moves."""
    original = _chapters(0.0, 300.0, 900.0)

    assert align_chapters_to_audio(original, 7200, 7200) == original


def test_align_ignores_a_difference_too_small_to_be_a_bulletin() -> None:
    """A few seconds of trim is not a removed bulletin and must not shift the songs."""
    original = _chapters(0.0, 300.0)

    assert align_chapters_to_audio(original, 7200, 7190) == original


def test_align_refuses_an_implausibly_large_difference() -> None:
    """If most of the slot is missing the slot is no baseline, so the tracklist stands."""
    original = _chapters(0.0, 300.0, 900.0)

    # half the slot absent: an excerpt or a bad duration, not a trimmed opening
    assert align_chapters_to_audio(original, 7200, 3600) == original


def test_align_shifts_chapter_ends_too() -> None:
    """A chapter's end moves with its start, so its length is preserved."""
    aligned = align_chapters_to_audio(
        [VrtChapter(position=1, name="a", start=400.0, end=500.0)], 7200, 6938.8
    )

    assert aligned[0].start == pytest.approx(138.8, abs=0.1)
    assert aligned[0].end == pytest.approx(238.8, abs=0.1)


# --- finding a station by the names other directories use -----------------------------


def test_station_matches_full_brand_name() -> None:
    """A listener searching the brand in full finds the station we abbreviate."""
    assert station_matches_query("StuBru Vuurland", "Studio Brussel Vuurland")
    assert station_matches_query("Studio Brussel", "studio brussel")


def test_station_matches_despite_a_broadcaster_prefix() -> None:
    """Other directories prefix their entries with the broadcaster; that must not block it."""
    assert station_matches_query("StuBru Vuurland", "VRT Studio Brussel Vuurland")
    assert station_matches_query("Radio 1", "VRT Radio 1")


def test_station_matches_the_abbreviation_of_its_own_name() -> None:
    """The synonym reaches the station spelled out in full, not only the ones we abbreviate."""
    assert station_matches_query("Studio Brussel", "stubru")
    assert station_matches_query("StuBru Vuurland", "stubru vuurland")


def test_station_matches_a_half_typed_name() -> None:
    """Results update while the listener types, so a word is matched from its start."""
    assert station_matches_query("Klara", "klar")
    assert station_matches_query("Klara Continuo", "klara cont")
    assert station_matches_query("Studio Brussel", "stu")
    assert station_matches_query("StuBru Vuurland", "stu")


def test_station_query_of_only_broadcaster_words_falls_back_to_the_name() -> None:
    """Dropping those words would leave nothing to tell the stations apart."""
    assert station_matches_query("VRT NWS", "vrt")
    assert not station_matches_query("Radio 1", "vrt")
    assert station_matches_query("Radio 1", "radio")


def test_station_does_not_match_a_different_station() -> None:
    """A query naming another station must not drag in unrelated ones."""
    assert not station_matches_query("StuBru Vuurland", "Studio Brussel UNTZ")
    assert not station_matches_query("Klara", "MNM Hits")


def test_station_match_is_case_and_punctuation_insensitive() -> None:
    """Directories punctuate station names differently."""
    assert station_matches_query("StuBru Vuurland", "studio-brussel / vuurland")


# --- artwork renditions ---------------------------------------------------------------


def test_sized_image_url_rewrites_the_original() -> None:
    """Hardcoded station logos are originals too, so they go through the same rewrite."""
    assert (
        sized_image_url("https://images.vrt.be/orig/2025/06/19/abc.png")
        == "https://images.vrt.be/w1280hx/2025/06/19/abc.png"
    )


def test_sized_image_url_leaves_other_hosts_alone() -> None:
    """Logos on VRT's radioplayer host have no rendition service."""
    url = "https://radioplayer.vrt.be/iframe/img/channelLogos/radio1classics.png"

    assert sized_image_url(url) == url
