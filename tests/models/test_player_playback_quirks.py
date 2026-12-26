"""Tests for the quirks in how a ``PlayerProtocol`` wants its audio delivered."""

from __future__ import annotations

import logging

import pytest

from music_assistant.models.player_protocol import PlaybackQuirk
from tests.common import MockProtocol, MockProvider, mock_player_mass

DEPRECATED_PROPERTIES = [
    ("fetches_files", PlaybackQuirk.FETCHES_FILES),
    ("requires_complete_files", PlaybackQuirk.REQUIRES_COMPLETE_FILES),
    ("requires_content_length", PlaybackQuirk.REQUIRES_CONTENT_LENGTH),
    ("requires_zero_wav_data_size", PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE),
]


class _DeclaringProtocol(MockProtocol):
    """A protocol that declares its quirks."""

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return two quirks."""
        return {PlaybackQuirk.FETCHES_FILES, PlaybackQuirk.REQUIRES_COMPLETE_FILES}


def test_a_protocol_has_no_quirks_by_default() -> None:
    """A protocol that declares nothing gets its audio the way every player does."""
    protocol = _protocol(MockProtocol)

    assert protocol.default_playback_quirks == set()
    assert protocol.playback_quirks == set()


def test_the_quirks_a_protocol_declares_are_the_ones_it_has() -> None:
    """What a provider declares for its player is what the server delivers by."""
    assert _protocol(_DeclaringProtocol).playback_quirks == {
        PlaybackQuirk.FETCHES_FILES,
        PlaybackQuirk.REQUIRES_COMPLETE_FILES,
    }


@pytest.mark.parametrize(("name", "quirk"), DEPRECATED_PROPERTIES)
def test_a_deprecated_property_of_an_outside_provider_still_counts(
    name: str, quirk: PlaybackQuirk
) -> None:
    """A provider from outside the repo that overrides one with True has its quirk."""
    needs_it = _protocol(_overriding(MockProtocol, name, value=True))
    needs_it_not = _protocol(_overriding(MockProtocol, name, value=False))
    declares_too = _protocol(_overriding(_DeclaringProtocol, name, value=True))

    assert needs_it.playback_quirks == {quirk}
    assert needs_it_not.playback_quirks == set()
    assert declares_too.playback_quirks == declares_too.default_playback_quirks | {quirk}


@pytest.mark.parametrize(("name", "quirk"), DEPRECATED_PROPERTIES)
def test_a_class_that_overrides_a_deprecated_property_is_warned_about_once(
    caplog: pytest.LogCaptureFixture, name: str, quirk: PlaybackQuirk
) -> None:
    """The warning names the class, the property and the quirk to declare instead."""
    with caplog.at_level(logging.WARNING):
        outside = _overriding(MockProtocol, name, value=True)
        for _ in range(2):
            assert _protocol(outside).playback_quirks == {quirk}

    (warning,) = [record.getMessage() for record in caplog.records]
    assert f"_OutsideProtocol overrides {name}," in warning
    assert f"declare {quirk} in default_playback_quirks instead" in warning


def _overriding(base: type[MockProtocol], name: str, *, value: bool) -> type[MockProtocol]:
    """
    Return a protocol class that overrides a deprecated property.

    :param base: The class to derive from.
    :param name: The name of the property.
    :param value: The value it returns.
    """
    return type("_OutsideProtocol", (base,), {name: property(lambda _self: value)})


def _protocol(protocol_class: type[MockProtocol]) -> MockProtocol:
    """
    Return a protocol of the given class.

    :param protocol_class: The class of the protocol.
    """
    return protocol_class(MockProvider("test", mass=mock_player_mass()), "player_1", "Player")
