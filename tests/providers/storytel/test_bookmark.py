"""Tests for the bookmark the Storytel provider writes when an item was played."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import Audiobook, ProviderMapping

from music_assistant.providers.storytel import Storytel
from music_assistant.providers.storytel.storytel_helper import StorytelHelper


def _book(duration: float) -> Audiobook:
    """Return an audiobook of the given duration."""
    return Audiobook(
        item_id="book",
        provider="storytel--test",
        name="Book",
        duration=duration,
        provider_mappings={
            ProviderMapping(
                item_id="book", provider_domain="storytel", provider_instance="storytel--test"
            )
        },
    )


@pytest.mark.parametrize(("duration", "bookmark"), [(3600, 3600), (3600.0, 3600), (3600.6, 3600)])
async def test_a_finished_book_is_bookmarked_at_a_whole_second(
    provider: Storytel, duration: float, bookmark: int
) -> None:
    """The bookmark of a finished book is its end in whole seconds, never past it."""
    set_bookmark = AsyncMock()
    provider._api = cast("StorytelHelper", Mock(set_bookmark=set_bookmark))
    provider._kids_mode = False

    await provider.on_played(
        MediaType.AUDIOBOOK, "book", fully_played=True, position=10, media_item=_book(duration)
    )

    set_bookmark.assert_awaited_once_with("book", bookmark, kids_mode=False)
    assert set_bookmark.await_args is not None
    assert type(set_bookmark.await_args.args[1]) is int
