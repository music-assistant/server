"""Errors raised by the streams controller."""

from __future__ import annotations

from music_assistant_models.errors import AudioError


class RadioStationFullError(AudioError):
    """Raised when a radio station refuses a listener because it has no room for more."""

    translation_key = "radio_station_full"

    def __init__(self, url: str) -> None:
        """
        Initialize the error.

        :param url: The stream url of the station that refused the listener.
        """
        super().__init__(f"Radio station has too many listeners right now: {url}")
