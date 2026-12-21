"""Tests for what an MPD player tells about the streams it fetches."""

from __future__ import annotations

from music_assistant.providers.mpd.player import MPDPlayer


def test_a_player_seeks_on_any_accept_ranges_header() -> None:
    """MPD takes `Accept-Ranges: none` as a sign it can seek, so its streams go out without it."""
    player = MPDPlayer.__new__(MPDPlayer)

    assert player.omit_accept_ranges_header is True
