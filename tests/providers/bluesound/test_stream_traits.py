"""Tests for what a Bluesound player tells about the streams it fetches."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from music_assistant.models.player_protocol import PlaybackQuirk
from music_assistant.providers.bluesound.player import BluesoundPlayer


def test_a_player_requires_a_content_length() -> None:
    """BluOS loops the audio without a content length, so every stream declares one."""
    player = BluesoundPlayer.__new__(BluesoundPlayer)

    assert PlaybackQuirk.REQUIRES_CONTENT_LENGTH in player.declared_playback_quirks


@pytest.mark.parametrize("can_seek", [True, False])
def test_a_player_seeks_in_a_file_while_it_reports_it_can_seek(can_seek: bool) -> None:
    """A player seeks in the file it plays by itself only while its status says it can seek."""
    player = BluesoundPlayer.__new__(BluesoundPlayer)
    player.status = MagicMock(can_seek=can_seek)

    assert player.can_seek_in_file is can_seek


def test_a_player_needs_short_segments() -> None:
    """A BluOS player asks for the short segments that it starts a hi-res track from."""
    player = BluesoundPlayer.__new__(BluesoundPlayer)

    assert player.needs_short_hls_segments is True
