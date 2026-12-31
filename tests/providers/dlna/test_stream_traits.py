"""Tests for what a DLNA player tells about the streams it fetches."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from music_assistant.constants import PlaybackQuality
from music_assistant.models.player_protocol import PlaybackQuirk
from music_assistant.providers.dlna.player import DLNAPlayer


def test_a_renderer_fetches_files() -> None:
    """A renderer is built around files, so it gets a track as a file where that is possible."""
    player = DLNAPlayer.__new__(DLNAPlayer)
    player.device = None

    assert PlaybackQuirk.FETCHES_FILES in player.declared_playback_quirks


def test_a_renderer_needs_no_content_length() -> None:
    """A stream that is not a file reaches a renderer without a made-up length."""
    player = DLNAPlayer.__new__(DLNAPlayer)
    player.device = None

    assert PlaybackQuirk.REQUIRES_CONTENT_LENGTH not in player.declared_playback_quirks


@pytest.mark.parametrize(
    ("model_name", "name", "gets_parts"),
    [
        ("NP30", "Living room", True),
        ("Cambridge Audio NP30", "Living room", True),
        # a renderer that names its model only in its own name
        (None, "Cambridge Audio NP30", True),
        ("Network Player", "np30 upstairs", True),
        ("CXN", "Cambridge Audio CXN", False),
        ("MediaRenderer", "Kitchen", False),
        (None, None, False),
    ],
)
def test_only_a_cambridge_audio_np30_gets_a_stream_as_a_part_of_a_file(
    model_name: str | None, name: str | None, gets_parts: bool
) -> None:
    """An NP30 asks for a station or a live source as a part of a file, by default."""
    player = DLNAPlayer.__new__(DLNAPlayer)
    player.device = MagicMock(manufacturer="Cambridge Audio", model_name=model_name)
    player.device.name = name

    quirks = player.declared_playback_quirks

    assert (PlaybackQuirk.REQUIRES_CONTENT_RANGE in quirks) is gets_parts
    assert PlaybackQuirk.FETCHES_FILES in quirks


@pytest.mark.parametrize(
    ("manufacturer", "keeps_next_track"),
    [
        ("Ivo Clarysse, Henner Zeller", True),
        ("Ivo Clarysse", True),
        ("CITECH", False),
        ("Linkplay Technology Inc.", False),
        (None, False),
    ],
)
def test_only_gmrender_keeps_its_old_next_track(
    manufacturer: str | None, keeps_next_track: bool
) -> None:
    """Only gmrender-resurrect is told to forget its next track by default."""
    player = DLNAPlayer.__new__(DLNAPlayer)
    player.device = MagicMock(manufacturer=manufacturer, model_name="gmediarender")

    quirks = player.declared_playback_quirks

    assert (PlaybackQuirk.KEEPS_OLD_NEXT_TRACK in quirks) is keeps_next_track


def test_every_quirk_can_be_tried_on_a_renderer() -> None:
    """A renderer has every quirk to try, the one that only this provider reads as well."""
    player = DLNAPlayer.__new__(DLNAPlayer)

    assert player.applicable_playback_quirks == set(PlaybackQuirk)


def test_a_renderer_that_is_not_known_yet_gets_a_stream_as_a_stream() -> None:
    """A renderer without a device behind it has no model to go by."""
    player = DLNAPlayer.__new__(DLNAPlayer)
    player.device = None

    assert PlaybackQuirk.REQUIRES_CONTENT_RANGE not in player.declared_playback_quirks


def test_a_renderer_defaults_to_lossless_uncompressed() -> None:
    """A renderer the user picked no playback quality for is streamed lossless, uncompressed."""
    player = DLNAPlayer.__new__(DLNAPlayer)

    assert player.default_playback_quality is PlaybackQuality.LOSSLESS_UNCOMPRESSED
