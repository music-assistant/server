"""Tests for what a DLNA player tells about the streams it fetches."""

from __future__ import annotations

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


def test_a_renderer_may_read_a_stream_in_blocks() -> None:
    """A renderer that asks for a part of a station or a live source gets that part."""
    player = DLNAPlayer.__new__(DLNAPlayer)
    player.device = None

    assert PlaybackQuirk.READS_STREAMS_IN_BLOCKS in player.declared_playback_quirks


def test_a_renderer_defaults_to_lossless_uncompressed() -> None:
    """A renderer the user picked no playback quality for is streamed lossless, uncompressed."""
    player = DLNAPlayer.__new__(DLNAPlayer)

    assert player.default_playback_quality is PlaybackQuality.LOSSLESS_UNCOMPRESSED
