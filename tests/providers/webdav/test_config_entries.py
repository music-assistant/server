"""Tests for the options page of a WebDAV source."""

from __future__ import annotations

from unittest.mock import MagicMock

from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from music_assistant.providers.filesystem_local.constants import CONF_ENTRY_RATINGS_AS_LIKES
from music_assistant.providers.webdav.provider import WebDAVFileSystemProvider


async def test_options_match_local_files() -> None:
    """The options are those of a Local files source, without the ratings it can not read."""
    provider = WebDAVFileSystemProvider.__new__(WebDAVFileSystemProvider)
    provider.config = MagicMock()
    provider.mass = MagicMock()
    provider.mass.config.get.return_value = {"content_type": "podcasts"}
    provider.mass.config.decrypt_string.side_effect = lambda value: value

    entries = await provider.get_config_entries()

    assert entries == await LocalFileSystemProvider.get_config_entries(provider)
    assert CONF_ENTRY_RATINGS_AS_LIKES.key not in {entry.key for entry in entries}
