"""Tests for building MPD filter expressions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant.providers.mpd_library.filters import all_of, tag_equals

from .conftest import SONGS

if TYPE_CHECKING:
    from .conftest import MPDServer


def test_quotes_and_backslashes_are_escaped() -> None:
    """Quotes and backslashes in a value are escaped, so they do not end it."""
    assert tag_equals("artist", "a\"b'c\\d") == '(artist == "a\\"b\\\'c\\\\d")'
    assert all_of("(a == 1)") == "(a == 1)"
    assert all_of("(a == 1)", "(b == 2)") == "((a == 1) AND (b == 2))"


async def test_every_song_is_found_by_its_uri(mpd_server: MPDServer) -> None:
    """Each song, whatever odd characters its uri holds, is found by an exact match on it."""
    for uri in SONGS:
        songs = await mpd_server.command("find", tag_equals("file", uri))
        assert [song["file"] for song in songs] == [uri]
