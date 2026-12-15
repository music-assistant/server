"""Errors raised by the streams controller, and the cause of an error for its log lines."""

from __future__ import annotations

from music_assistant_models.errors import AudioError


class RadioStreamRefusedError(AudioError):
    """Raised when a radio station refuses the connection to its stream."""

    translation_key = "radio_stream_refused"

    def __init__(self, url: str, reason: str) -> None:
        """
        Initialize the error.

        :param url: The stream url of the station that refused the connection.
        :param reason: The status and reason the station answered with, e.g. "403 Forbidden".
        """
        super().__init__(
            f"Radio station refused the connection ({reason}): {url}",
            translation_args=[reason],
        )


class AudioSourceSupersededError(AudioError):
    """Raised when the session of a live source no longer plays by the time a stream claims it."""


def root_cause(err: BaseException) -> BaseException:
    """Return the deepest error in a chain of re-raises that still says something."""
    # a bare TimeoutError() ends plenty of chains: taking it would report nothing
    deepest = err
    while (cause := err.__cause__) is not None:
        err = cause
        if str(err):
            deepest = err
    return deepest
