"""The ids queues have of their own, and the stored links between players and those ids."""

from __future__ import annotations

import hashlib
from collections import Counter
from typing import TYPE_CHECKING, Any

from music_assistant.controllers.player_queues.constants import QUEUE_ID_PATTERN, QUEUE_ID_PREFIX

if TYPE_CHECKING:
    from collections.abc import Container


def derived_queue_id(player_id: str) -> str:
    """
    Return the queue id that follows from a player id, for a player without a stored config.

    :param player_id: The id of the player.
    """
    return f"{QUEUE_ID_PREFIX}{hashlib.sha256(player_id.encode()).hexdigest()[:16]}"


def valid_queue_id_links(stored: Any, stored_player_ids: Container[str]) -> dict[str, str]:
    """
    Return the stored links between players and the ids of their queues that can be used.

    An entry is a link when its player id is no path in the settings and its queue id has
    the shape of one. A link can be used when neither id is used by another link, as the
    other id of a link, or as the id of a player with a stored config.

    :param stored: The stored links, by player id, as they are in the settings.
    :param stored_player_ids: The ids of the players that have a stored config.
    """
    if not isinstance(stored, dict):
        return {}
    links = {
        player_id: queue_id
        for player_id, queue_id in stored.items()
        if isinstance(player_id, str)
        and player_id
        and "/" not in player_id
        and isinstance(queue_id, str)
        and QUEUE_ID_PATTERN.fullmatch(queue_id)
    }
    uses = Counter(links.values())
    return {
        player_id: queue_id
        for player_id, queue_id in links.items()
        if player_id not in uses
        and uses[queue_id] == 1
        and queue_id not in links
        and queue_id not in stored_player_ids
    }
