"""Tests for the bass boost of the DSP loudness filter."""

from __future__ import annotations

import pytest

from music_assistant.helpers.dsp_loudness import (
    initial_reference_volume,
    loudness_bass_db,
)


@pytest.mark.parametrize(
    ("volume", "reference", "bass_db"),
    [
        (20, 40, 4.0),
        (4, 40, 8.0),
        (0, 40, 8.0),
        (40, 40, 0.0),
        (60, 40, 0.0),
    ],
    ids=["half_at_10_db", "capped", "muted", "reference", "louder"],
)
def test_bass_boost_follows_the_volume_below_the_reference(
    volume: int, reference: int, bass_db: float
) -> None:
    """The boost grows by 0.4 dB per dB below the reference, half the slider being 10 dB."""
    assert loudness_bass_db(volume, reference) == bass_db


@pytest.mark.parametrize(
    ("volume", "reference"),
    [(90, 70), (5, 20), (45, 45), (None, None)],
    ids=["loud", "quiet", "within", "unknown"],
)
def test_loudness_starts_from_the_current_volume(volume: int | None, reference: int | None) -> None:
    """Loudness switched on takes the volume now within 20 to 70."""
    assert initial_reference_volume(volume) == reference
