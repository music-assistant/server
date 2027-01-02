"""Tests for the script that fits the format directions of the Character index."""

from pathlib import Path

import numpy as np
import pytest
import soundfile

from music_assistant.providers.sonic_analysis.provider import CLAP_SKIP_SECONDS
from scripts.fit_clap_format_directions import (
    EXCERPT_SECONDS,
    LEAD_SECONDS,
    SAMPLE_RATE,
    cut_excerpt,
    fit_directions,
)


def test_fit_finds_the_directions_the_differences_lie_along() -> None:
    """Differences made of two directions plus a little noise give back those two."""
    rng = np.random.default_rng(0)
    planted, _ = np.linalg.qr(rng.standard_normal((64, 2)))
    differences = rng.standard_normal((200, 2)) @ planted.T + 0.01 * rng.standard_normal((200, 64))

    directions = fit_directions(differences, 2)

    np.testing.assert_allclose(directions @ directions.T, np.eye(2), atol=1e-9)
    # every planted direction lies inside the fitted space
    np.testing.assert_allclose(np.linalg.norm(directions @ planted, axis=0), 1, atol=1e-3)


def test_excerpt_holds_the_window_sonic_analysis_embeds(tmp_path: Path) -> None:
    """The window starts where the provider starts it, with the lead in front of it."""
    rate = 22050
    seconds = np.arange(60 * rate, dtype=np.float32) / rate
    track = tmp_path / "track.flac"
    # the value of a sample is its time in the track, scaled to fit
    soundfile.write(track, seconds / 100, rate, subtype="PCM_24")

    cut = cut_excerpt(track, tmp_path)

    assert cut is not None
    excerpt, window_start = cut
    audio, excerpt_rate = soundfile.read(excerpt, dtype="float32")
    assert excerpt_rate == SAMPLE_RATE
    assert len(audio) == EXCERPT_SECONDS * SAMPLE_RATE
    assert window_start == LEAD_SECONDS * SAMPLE_RATE
    assert audio[window_start] * 100 == pytest.approx(CLAP_SKIP_SECONDS, abs=0.01)


def test_track_shorter_than_the_excerpt_is_skipped(tmp_path: Path) -> None:
    """A track too short to cut the excerpt from gives nothing."""
    track = tmp_path / "short.flac"
    soundfile.write(track, np.zeros(10 * SAMPLE_RATE, dtype=np.float32), SAMPLE_RATE)

    assert cut_excerpt(track, tmp_path) is None
