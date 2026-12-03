"""
The volume normalization gain of an item played with Automatic normalization.

An item without a loudness value of its own plays at one gain, chosen from the best estimate
before its first sample. Every stream of the item (a seek, a resume, a second reader, the fade
into it and its own audio after the fade) plays at that gain, whatever is measured meanwhile.
The gain lives as long as the stream details of the item.
"""

from __future__ import annotations

import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from music_assistant_models.streamdetails import StreamDetails


@dataclass(frozen=True)
class ItemGain:
    """The volume normalization gain of an item."""

    # gain in dB from the first sample of the item
    start_gain: float


class ItemGains:
    """The gains of the items that play, each kept as long as the stream details of its item."""

    def __init__(self) -> None:
        """Initialize the registry."""
        # by the id of the stream details; an entry leaves with its stream details
        self._gains: dict[int, ItemGain] = {}

    def get(self, streamdetails: StreamDetails) -> ItemGain | None:
        """
        Return the gain of an item, or None when it has none yet.

        :param streamdetails: The stream details of the item.
        """
        return self._gains.get(id(streamdetails))

    def get_or_create(self, streamdetails: StreamDetails, start_gain: float) -> ItemGain:
        """
        Return the gain of an item, giving it one that starts at the given gain when it has none.

        :param streamdetails: The stream details of the item.
        :param start_gain: Gain in dB the item plays at from its first sample, if it has no gain.
        """
        key = id(streamdetails)
        if (gain := self._gains.get(key)) is None:
            gain = self._gains[key] = ItemGain(start_gain=start_gain)
            weakref.finalize(streamdetails, self._gains.pop, key, None)
        return gain
