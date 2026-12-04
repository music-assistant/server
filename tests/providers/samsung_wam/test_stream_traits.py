"""Tests for what a Samsung WAM player tells about the streams it fetches."""

from __future__ import annotations

from music_assistant.providers.samsung_wam.player import WamPlayer


def test_a_speaker_requires_a_content_length() -> None:
    """A WAM speaker gets a content length on every stream."""
    player = WamPlayer.__new__(WamPlayer)

    assert player.requires_content_length is True


def test_a_speaker_fetches_files() -> None:
    """A WAM speaker gets a track played on its own as a file with its exact length."""
    player = WamPlayer.__new__(WamPlayer)

    assert player.fetches_files is True


def test_a_speaker_requires_complete_files() -> None:
    """A file for a WAM speaker is filled up with silence to the length it declared."""
    player = WamPlayer.__new__(WamPlayer)

    assert player.requires_complete_files is True
