"""
The streams that players fetch in parts, kept between their requests.

A player that fetches a file, an HLS stream or a live HLS stream asks for one part after the
other, each in a request of its own. Such a stream is kept here, a few per player.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, NamedTuple, Protocol

from music_assistant.controllers.streams.file_stream import FileStream

if TYPE_CHECKING:
    from music_assistant.controllers.streams.mixed_track import MixedTrack

# The streams a player keeps of each kind (files, HLS streams, live HLS streams): the track
# that plays and its neighbours.
MAX_KEPT_STREAMS_PER_PLAYER: Final[int] = 3

# The track that plays and the one after it: the files and HLS streams that keep the audio of
# their mixes.
MAX_KEPT_MIXES_PER_PLAYER: Final[int] = 2


class KeptStreamKey(NamedTuple):
    """What makes a kept stream: an item of a playback session, from the position it starts at."""

    session_id: str
    # the queue, or the player of a live source
    owner_id: str
    # the queue item, or the live source
    item_id: str
    start_position: int


class KeptStream(Protocol):
    """A stream that a player fetches in parts, kept between its requests."""

    # the stream it is cut from, for a track that is mixed with its neighbours
    mix: MixedTrack | None

    @property
    def in_use(self) -> bool:
        """Return whether the stream is being sent to a player."""
        ...

    def close(self) -> None:
        """Give up what the stream keeps."""
        ...


class KeptStreams[StreamT: KeptStream = FileStream]:
    """The streams that players fetch in parts, kept between their requests."""

    def __init__(self) -> None:
        """Initialize instance."""
        self._streams: dict[str, dict[KeptStreamKey, StreamT]] = {}

    def get(self, player_id: str, key: KeptStreamKey, *, any_start: bool = False) -> StreamT | None:
        """
        Return the kept stream a player fetches an item as, if it exists.

        :param player_id: The id the player fetches the stream under.
        :param key: The item and the playback it belongs to.
        :param any_start: Whether a stream of the item from another position will do, for a
            part of a play that started before the item's start moved to its next play.
        """
        if (stream := self.get_exact(player_id, key)) is not None:
            return stream
        streams = self._streams.get(player_id, {})
        # a fade into a track moves the position the track starts at
        return next(
            (
                stream
                for known, stream in streams.items()
                if (any_start or stream.mix is not None) and known[:3] == key[:3]
            ),
            None,
        )

    def get_exact(self, player_id: str, key: KeptStreamKey) -> StreamT | None:
        """
        Return the kept stream a player fetches an item as from the position the key names.

        :param player_id: The id the player fetches the stream under.
        :param key: The item, the playback it belongs to and the position its stream starts at.
        """
        return self._streams.get(player_id, {}).get(key)

    def start_after_fade(self, session_id: str, owner_id: str, item_id: str) -> float | None:
        """
        Return the position in an item its kept stream counts from, if a fade leads into it.

        :param session_id: The playback session the item belongs to.
        :param owner_id: The queue the item is on.
        :param item_id: The queue item.
        :return: The position in seconds, None when no stream is kept that starts with a fade.
        """
        return next(
            (
                stream.mix.start_after_fade
                for streams in self._streams.values()
                for known, stream in streams.items()
                if known[:3] == (session_id, owner_id, item_id)
                and stream.mix is not None
                and stream.mix.start_after_fade is not None
            ),
            None,
        )

    def add(self, player_id: str, key: KeptStreamKey, stream: StreamT) -> None:
        """
        Add the stream a player fetches an item as, in place of the oldest it has too many.

        :param player_id: The id the player fetches the stream under.
        :param key: The item and the playback it belongs to.
        :param stream: The stream to keep.
        """
        streams = self._streams.setdefault(player_id, {})
        # the track that plays has a request open, and keeps its stream
        unread = [known for known, other in streams.items() if not other.in_use]
        streams[key] = stream
        for known in unread[: max(len(streams) - MAX_KEPT_STREAMS_PER_PLAYER, 0)]:
            streams.pop(known).close()
        # the audio of a mix is only kept for the track that plays and the one after it
        for known in list(streams)[:-MAX_KEPT_MIXES_PER_PLAYER]:
            if streams[known].mix is not None and known in unread:
                streams.pop(known).close()

    def discard(self, player_id: str, stream: StreamT) -> None:
        """
        Stop keeping a stream a player fetches, and give up what it keeps.

        :param player_id: The id the player fetches the stream under.
        :param stream: The stream to let go of.
        """
        streams = self._streams.get(player_id, {})
        for key in [key for key, kept in streams.items() if kept is stream]:
            del streams[key]
        stream.close()

    def release(self, owner_id: str, current_session_id: str | None) -> None:
        """
        Release the kept streams of an owner that belong to a session it moved past.

        :param owner_id: The queue, or the player of a live source, whose streams to release.
        :param current_session_id: The session that owns playback now, if any.
        """
        for player_id, streams in list(self._streams.items()):
            for key in list(streams):
                if key.owner_id == owner_id and key.session_id != current_session_id:
                    streams.pop(key).close()
            if not streams:
                del self._streams[player_id]
