"""Focused behavior tests for the native safe queue-removal handler."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
from music_assistant_models.errors import InvalidCommand, InvalidDataError

from music_assistant.providers.fastmcp_server.commands.queue import remove_items_safe


def _wire_queue(
    mass: MagicMock,
    ids: list[str],
    *,
    current_index: int | None = None,
    last_locked_index: int | None = None,
) -> None:
    indices = {item_id: index for index, item_id in enumerate(ids)}
    mass.player_queues.get.return_value = SimpleNamespace(
        current_index=current_index,
        last_locked_index=last_locked_index,
    )
    mass.player_queues.index_by_id.side_effect = lambda _queue_id, item_id: indices.get(item_id)
    mass.player_queues.delete_item.side_effect = lambda _queue_id, item_id: indices.pop(
        item_id, None
    )


async def test_remove_items_safe_reports_every_requested_item(mock_mass: MagicMock) -> None:
    """Removed, played, buffered, and missing ids land in distinct buckets."""
    _wire_queue(mock_mass, ["played", "buffered", "remove"], current_index=0, last_locked_index=1)

    result = await remove_items_safe(
        mock_mass,
        "q1",
        ["played", "buffered", "remove", "missing"],
    )

    assert result.skipped_played == ["played"]
    assert result.skipped_buffered == ["buffered"]
    assert result.removed == ["remove"]
    assert result.not_found == ["missing"]
    assert mock_mass.player_queues.delete_item.call_args_list == [call("q1", "remove")]


async def test_remove_items_safe_keeps_partial_batch_ack(mock_mass: MagicMock) -> None:
    """A stale id does not discard acknowledgements for successful removals."""
    _wire_queue(mock_mass, ["a", "b"])

    result = await remove_items_safe(mock_mass, "q1", ["a", "missing", "b"])

    assert result.removed == ["a", "b"]
    assert result.not_found == ["missing"]


async def test_remove_items_safe_reports_a_refused_delete_as_buffered_and_goes_on(
    mock_mass: MagicMock,
) -> None:
    """A delete the queue refuses is reported as buffered and the rest of the batch is removed."""
    _wire_queue(mock_mass, ["racy", "after"])
    remove = mock_mass.player_queues.delete_item.side_effect

    def _delete(queue_id: str, item_id: str) -> None:
        if item_id == "racy":
            raise InvalidCommand("already lined up")
        remove(queue_id, item_id)

    mock_mass.player_queues.delete_item.side_effect = _delete

    result = await remove_items_safe(mock_mass, "q1", ["racy", "after"])

    assert result.skipped_buffered == ["racy"]
    assert result.removed == ["after"]


async def test_remove_items_safe_requires_ids(mock_mass: MagicMock) -> None:
    """An empty request is rejected before queue lookup."""
    with pytest.raises(InvalidDataError, match="item id"):
        await remove_items_safe(mock_mass, "q1", [])


async def test_remove_items_safe_rejects_unknown_queue(mock_mass: MagicMock) -> None:
    """Unknown queue ids fail before any deletion attempt."""
    mock_mass.player_queues.get.return_value = None
    with pytest.raises(InvalidDataError, match="q-missing"):
        await remove_items_safe(mock_mass, "q-missing", ["a"])
