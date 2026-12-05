"""Tests for the options page of a Local files source."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from music_assistant_models.config_entries import ConfigActionResult

from music_assistant.mass import MusicAssistant
from music_assistant.models.troubleshoot import TroubleshootProblem
from music_assistant.providers.filesystem_local.constants import (
    CONF_CONTENT_TYPE,
    CONF_ENTRY_MISSING_ALBUM_ARTIST,
    CONF_MISSING_ALBUM_ARTIST_ACTION,
    CONF_REREAD_ALL_FILES,
)
from tests.providers.filesystem_local.conftest import make_provider

if TYPE_CHECKING:
    from mashumaro import DataClassDictMixin


async def test_the_options_keep_the_content_type_as_it_was(
    mass_minimal: MusicAssistant,
    tmp_path: Path,
    localize: Callable[[DataClassDictMixin], dict[str, Any]],
) -> None:
    """The content type stays a read-only line with its own label, not the setup question."""
    provider = make_provider(mass_minimal, tmp_path / "Music")

    entries = await provider.get_config_entries()

    content_type = next(entry for entry in entries if entry.key == CONF_CONTENT_TYPE)
    shown = localize(replace(content_type, translation_owner=provider.translation_owner))
    assert shown["label"] == "Content type in media folder(s)"
    assert shown["read_only"] is True
    assert shown["expanded_options"] is False


async def test_the_options_offer_to_read_all_files_again(
    mass_minimal: MusicAssistant,
    tmp_path: Path,
    localize: Callable[[DataClassDictMixin], dict[str, Any]],
) -> None:
    """The options offer a button to read all files again, which reports what it started."""
    provider = make_provider(mass_minimal, tmp_path / "Music")

    entries = await provider.get_config_entries()

    button = next(entry for entry in entries if entry.key == CONF_REREAD_ALL_FILES)
    shown = localize(replace(button, translation_owner=provider.translation_owner))
    assert shown["label"] == "Read all files again"
    assert shown["action_label"] == "Read all files again"
    result = ConfigActionResult(
        translation_key=f"{CONF_REREAD_ALL_FILES}.result",
        translation_owner=provider.translation_owner,
    )
    assert localize(result)["message"].startswith("All files of this source are read again")


@pytest.mark.parametrize(("content_type", "offered"), [("music", True), ("audiobooks", False)])
async def test_troubleshoot_offers_the_album_artist_choice_for_music(
    mass_minimal: MusicAssistant, tmp_path: Path, content_type: str, offered: bool
) -> None:
    """A music folder offers the album artist of untagged tracks for an album that is split up."""
    provider = make_provider(mass_minimal, tmp_path / "Music")
    provider.config.values = {CONF_MISSING_ALBUM_ARTIST_ACTION: CONF_ENTRY_MISSING_ALBUM_ARTIST}
    provider.media_content_type = content_type

    problems = await provider.get_troubleshoot_problems()

    assert problems == (
        [TroubleshootProblem("album_split", settings={CONF_MISSING_ALBUM_ARTIST_ACTION: None})]
        if offered
        else []
    )
