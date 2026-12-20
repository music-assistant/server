"""
The queue items that streams decided to play, from before they read any of them.

A claim holds its queue item for the playback session its stream is part of, and no longer
once the queue the item is on plays in another session or in none.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.queue_item import QueueItem

    from music_assistant.controllers.streams.audio_buffer import AudioBuffer
    from music_assistant.mass import MusicAssistant


@dataclass(eq=False)
class ItemClaim:
    """A stream's decision to play a queue item, from before it has read any of the item."""

    # who claims, for log lines
    name: str
    # the playback session the stream is part of, the only one the claim holds the item for
    session_id: str | None
    queue_item: QueueItem | None = None


class ItemClaims:
    """The claims of the streams on the queue items they decided to play."""

    def __init__(self, mass: MusicAssistant) -> None:
        """
        Initialize the item claims.

        :param mass: The MusicAssistant instance.
        """
        self.mass = mass
        # the queue items that streams decided to play. An item keeps the source of whichever
        # buffer it has or gets for as long as it is claimed, also before any of it is read,
        # in the playback session of the stream that claims it
        self._claims: set[ItemClaim] = set()

    def item_claimed(self, queue_item: QueueItem) -> bool:
        """
        Return whether a stream of its queue's playback session decided to play the item.

        :param queue_item: The queue item to check.
        """
        return any(self._claim_holds(claim, queue_item) for claim in self._claims)

    def claim_item(self, queue_item: QueueItem, session_id: str, name: str) -> Callable[[], None]:
        """
        Claim a queue item for a consumer that decided to play it, before it reads any of it.

        Until the claim ends the item's audio is kept for the playback session of its queue,
        whatever the queue plays now or next.

        :param queue_item: The queue item the consumer decided to play.
        :param session_id: The playback session the consumer plays in.
        :param name: Who claims, for log lines.
        :return: Ends the claim. To be called exactly once, however the consumer ends.
        """
        claim = ItemClaim(name, session_id)
        self.move_claim(claim, queue_item)
        return partial(self.move_claim, claim, None)

    def claimed_items(self, queue_id: str) -> list[QueueItem]:
        """
        Return the items a stream of the given queue's playback session decided to play.

        :param queue_id: The queue to look at.
        """
        return [
            queue_item
            for claim in self._claims
            if (queue_item := claim.queue_item) is not None
            and queue_item.queue_id == queue_id
            and self._claim_holds(claim, queue_item)
        ]

    def holding_claims(self) -> list[ItemClaim]:
        """Return the claims that hold their queue item."""
        return [
            claim
            for claim in self._claims
            if (queue_item := claim.queue_item) is not None and self._claim_holds(claim, queue_item)
        ]

    def move_claim(self, claim: ItemClaim, queue_item: QueueItem | None) -> None:
        """
        Move a stream's claim to the queue item it decided to play, or end it.

        :param claim: The stream's claim.
        :param queue_item: The item the stream plays from here on, or None when it is done.
        """
        let_go, claim.queue_item = claim.queue_item, queue_item
        if queue_item is None:
            self._claims.discard(claim)
        else:
            self._claims.add(claim)
        if let_go is None or let_go is queue_item:
            return
        # nothing may need the source of the item the stream let go of any more
        if (streamdetails := let_go.streamdetails) is not None and (
            audio_buffer := cast("AudioBuffer | None", streamdetails.buffer)
        ) is not None:
            audio_buffer.release_if_unneeded()

    def playback_session(self, queue_item: QueueItem) -> str | None:
        """
        Return the playback session of the queue an item is on, or None if nothing plays there.

        :param queue_item: The queue item to look up.
        """
        queue_data = self.mass.player_queues.queue_data_or_none(queue_item.queue_id)
        return queue_data.session_id if queue_data is not None else None

    def _claim_holds(self, claim: ItemClaim, queue_item: QueueItem) -> bool:
        """
        Return whether a stream's claim holds a queue item.

        A claim holds its item for the playback it was made for only: no longer once that
        session ended, and not on the queue the item moved to.

        :param claim: The stream's claim.
        :param queue_item: The queue item to hold.
        """
        if claim.queue_item is not queue_item:
            return False
        session_id = self.playback_session(queue_item)
        return session_id is not None and claim.session_id == session_id
