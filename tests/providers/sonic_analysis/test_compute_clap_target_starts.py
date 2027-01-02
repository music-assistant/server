"""Unit tests for the deterministic CLAP target-start planner."""

from __future__ import annotations

from music_assistant.providers.sonic_analysis.provider import (
    CLAP_SKIP_SECONDS,
    CLAP_WINDOW_SECONDS,
    compute_clap_target_starts,
)

SR = 22050


def test_target_starts_below_one_second_returns_empty() -> None:
    """Tracks under 1s of audio are unusable; caller must skip CLAP entirely."""
    assert compute_clap_target_starts(0.5, 8, SR) == []
    assert compute_clap_target_starts(0.99, 1, SR) == []


def test_target_starts_under_window_seconds_returns_whole_clip() -> None:
    """Tracks shorter than one window feed the whole clip (CLAP wrapper pads)."""
    assert compute_clap_target_starts(3.0, 8, SR) == [0]
    assert compute_clap_target_starts(1.0, 1, SR) == [0]


def test_target_starts_under_skip_plus_window_uses_middle_seven() -> None:
    """Tracks shorter than skip+window fall back to middle-7s placement."""
    duration = 30.0
    expected_start_seconds = (duration - CLAP_WINDOW_SECONDS) / 2.0
    assert compute_clap_target_starts(duration, 8, SR) == [int(expected_start_seconds * SR)]


def test_target_starts_long_track_preset_one() -> None:
    """Long track + Fast preset → single window at the skip mark."""
    assert compute_clap_target_starts(120.0, 1, SR) == [CLAP_SKIP_SECONDS * SR]


def test_target_starts_long_track_thorough_evenly_spaced() -> None:
    """Thorough leaves the final 15 seconds out when all eight windows fit."""
    duration = 240.0
    result = compute_clap_target_starts(duration, 8, SR)
    assert len(result) == 8
    assert result[0] == CLAP_SKIP_SECONDS * SR
    assert result[-1] + CLAP_WINDOW_SECONDS * SR == 225 * SR
    assert all(result[i + 1] - result[i] >= CLAP_WINDOW_SECONDS * SR for i in range(7))


def test_target_starts_short_track_caps_effective_n() -> None:
    """Thorough trims only the spare second rather than losing the second window."""
    assert compute_clap_target_starts(60.0, 8, SR) == [45 * SR, 52 * SR]


def test_target_starts_balanced_preset_three_windows_long_track() -> None:
    """Balanced fits three complete windows between 15% and 85% of the track."""
    assert compute_clap_target_starts(120.0, 3, SR) == [18 * SR, 56 * SR + SR // 2, 95 * SR]


def test_target_starts_balanced_short_track() -> None:
    """Balanced keeps the single-window fallback and the capped two-window budget."""
    assert compute_clap_target_starts(58.0, 3, SR) == [45 * SR]
    assert compute_clap_target_starts(60.0, 3, SR) == [9 * SR, 44 * SR]


def test_target_starts_exactly_skip_plus_window_collapses_to_single() -> None:
    """A track of exactly skip+window seconds has zero usable spread → single window."""
    duration = float(CLAP_SKIP_SECONDS + CLAP_WINDOW_SECONDS)
    assert compute_clap_target_starts(duration, 8, SR) == [CLAP_SKIP_SECONDS * SR]


def test_target_starts_just_below_skip_plus_window_uses_middle() -> None:
    """A 51.5s track is just under skip+window — middle-7s fallback."""
    duration = 51.5
    expected_start = int(((duration - CLAP_WINDOW_SECONDS) / 2.0) * SR)
    assert compute_clap_target_starts(duration, 8, SR) == [expected_start]


def test_target_starts_deterministic() -> None:
    """Same inputs return identical lists across repeated calls."""
    a = compute_clap_target_starts(180.0, 5, SR)
    b = compute_clap_target_starts(180.0, 5, SR)
    assert a == b
