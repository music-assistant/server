"""Tests for the DBN postprocessor."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np
import pytest

from music_assistant.providers.smart_fades.dbn_postprocessor import NEG_INF, DBNDownBeatTracker

if TYPE_CHECKING:
    from numpy.typing import NDArray


def test_state_space_sizes() -> None:
    """Test that the bar state space has correct dimensions."""
    positions, intervals = DBNDownBeatTracker._build_bar_state_space(
        num_beats=4, min_interval=14, max_interval=55
    )
    # Each interval i contributes i states, repeated for each beat
    expected_states = sum(range(14, 56)) * 4
    assert len(positions) == expected_states
    assert len(intervals) == expected_states
    # Positions for a 4-beat bar range from [0, 4)
    assert positions.min() >= 0.0
    assert positions.max() < 4.0


def test_state_space_small() -> None:
    """Test state space with small interval range for easy verification."""
    positions, _intervals = DBNDownBeatTracker._build_bar_state_space(
        num_beats=2, min_interval=3, max_interval=4
    )
    # interval=3: 3 states, interval=4: 4 states, x 2 beats = 14 states
    assert len(positions) == 14
    # Beat 0 positions: [0/3, 1/3, 2/3, 0/4, 1/4, 2/4, 3/4]
    # Beat 1 positions: [1+0/3, 1+1/3, 1+2/3, 1+0/4, 1+1/4, 1+2/4, 1+3/4]
    assert positions[0] == pytest.approx(0.0)
    assert positions[7] == pytest.approx(1.0)


def test_tempo_transitions_structure() -> None:
    """Test the pruned tempo transitions keep a contiguous source range per destination."""
    trans_to_from, lo, hi, max_trans = DBNDownBeatTracker._build_tempo_transitions(
        min_interval=14, max_interval=55, transition_lambda=100
    )
    num_intervals = 55 - 14 + 1
    assert trans_to_from.shape == (num_intervals, num_intervals)
    for to_i in range(num_intervals):
        kept = np.nonzero(trans_to_from[to_i] > NEG_INF)[0]
        assert lo[to_i] == kept[0]
        assert hi[to_i] == kept[-1] + 1
        assert lo[to_i] <= to_i < hi[to_i]
        # keeping the tempo is always the most likely transition
        assert max_trans[to_i] == trans_to_from[to_i, to_i]
    pruned_as_inf = np.where(trans_to_from > NEG_INF, trans_to_from, np.float32(-np.inf))
    np.testing.assert_array_equal(pruned_as_inf, _reference_transitions(14, 55, 100))


def test_dbn_tracker_constant_tempo() -> None:
    """Test that the DBN produces regular beats for a constant-tempo signal."""
    fps = 50
    bpm = 120.0
    duration = 10.0  # seconds
    num_frames = int(duration * fps)

    # Synthesize activations: strong peaks at expected beat positions
    interval = 60.0 / bpm * fps  # frames per beat
    beat_act = np.full(num_frames, 0.05)
    downbeat_act = np.full(num_frames, 0.02)
    for i in range(int(duration * bpm / 60)):
        frame = int(i * interval)
        if frame < num_frames:
            beat_act[frame] = 0.95
            if i % 4 == 0:
                downbeat_act[frame] = 0.95

    combined = np.column_stack(
        [
            np.maximum(beat_act - downbeat_act, 1e-5),
            downbeat_act,
        ]
    )

    tracker = DBNDownBeatTracker(beats_per_bar=[4], min_bpm=55, max_bpm=215, fps=fps)
    result, _num_beats = tracker(combined)

    # Should detect ~20 beats in 10s at 120 BPM
    beat_times = result[:, 0]
    assert 18 <= len(beat_times) <= 22

    # Inter-beat intervals should be close to 0.5s
    ibis = np.diff(beat_times)
    assert np.all(np.abs(ibis - 0.5) < 0.06)

    # Should have downbeats (beat_position == 1)
    downbeat_mask = result[:, 1] == 1
    assert downbeat_mask.sum() >= 2


def test_dbn_tracker_fills_intro_gaps() -> None:
    """Test that the DBN fills in regular beats even when the intro has no peaks."""
    fps = 50
    bpm = 120.0
    duration = 10.0
    num_frames = int(duration * fps)

    interval = 60.0 / bpm * fps
    beat_act = np.full(num_frames, 0.05)
    downbeat_act = np.full(num_frames, 0.02)

    # Only place peaks after 5s (second half)
    for i in range(int(5.0 * bpm / 60), int(duration * bpm / 60)):
        frame = int(i * interval)
        if frame < num_frames:
            beat_act[frame] = 0.95
            if i % 4 == 0:
                downbeat_act[frame] = 0.95

    combined = np.column_stack(
        [
            np.maximum(beat_act - downbeat_act, 1e-5),
            downbeat_act,
        ]
    )

    tracker = DBNDownBeatTracker(beats_per_bar=[4], min_bpm=55, max_bpm=215, fps=fps, threshold=0.0)
    result, _num_beats = tracker(combined)

    beat_times = result[:, 0]
    # DBN should still find beats in the first 5s via tempo continuity
    early_beats = beat_times[beat_times < 5.0]
    assert len(early_beats) >= 5, f"Expected beats in intro region, got {len(early_beats)}"


def test_winning_meter_is_returned() -> None:
    """A 4/4 activation pattern reports beats_per_bar=4 alongside the beats."""
    fps = 50
    bpm = 120.0
    duration = 20.0
    num_frames = int(duration * fps)

    interval = 60.0 / bpm * fps
    beat_act = np.full(num_frames, 0.05)
    downbeat_act = np.full(num_frames, 0.02)
    for i in range(int(duration * bpm / 60)):
        frame = int(i * interval)
        if frame < num_frames:
            beat_act[frame] = 0.95
            if i % 4 == 0:
                downbeat_act[frame] = 0.95

    combined = np.column_stack(
        [
            np.maximum(beat_act - downbeat_act, 1e-5),
            downbeat_act,
        ]
    )

    tracker = DBNDownBeatTracker(beats_per_bar=[3, 4], min_bpm=55, max_bpm=215, fps=fps)
    result, num_beats = tracker(combined)

    assert num_beats == 4
    assert len(result) > 0


def test_dbn_tracker_output_format() -> None:
    """Test that output matches the madmom interface: (M, 2) with [time, beat_pos]."""
    fps = 50
    num_frames = 500  # 10s
    rng = np.random.default_rng(42)
    combined = rng.uniform(0.01, 0.1, (num_frames, 2)).astype(np.float64)
    # Place a few clear peaks
    for i in range(0, num_frames, 25):  # 120 BPM
        combined[i, 0] = 0.9
        if (i // 25) % 4 == 0:
            combined[i, 1] = 0.9

    tracker = DBNDownBeatTracker(beats_per_bar=[4], min_bpm=55, max_bpm=215, fps=fps)
    result, _num_beats = tracker(combined)

    assert result.ndim == 2
    assert result.shape[1] == 2
    # Column 0: times in seconds, should be positive and sorted
    assert np.all(result[:, 0] >= 0)
    assert np.all(np.diff(result[:, 0]) > 0)
    # Column 1: beat positions, integers 1..num_beats
    assert np.all(result[:, 1] >= 1)
    assert np.all(result[:, 1] <= 4)


@pytest.mark.parametrize(
    ("bpm_start", "bpm_end", "meter", "intro", "outro"),
    [
        (120.0, 120.0, 4, 0, 0),
        (100.0, 100.0, 3, 0, 0),
        (90.0, 140.0, 4, 0, 0),
        (128.0, 128.0, 4, 400, 0),
        (128.0, 128.0, 4, 0, 400),
    ],
)
@pytest.mark.parametrize("correct", [True, False])
def test_matches_reference_viterbi(
    bpm_start: float, bpm_end: float, meter: int, intro: int, outro: int, correct: bool
) -> None:
    """Test the tracker returns exactly what a frame-by-frame Viterbi returns."""
    activations = _activations(1500, bpm_start, bpm_end, meter, seed=7, intro=intro, outro=outro)
    tracker = DBNDownBeatTracker(beats_per_bar=[3, 4], correct=correct, threshold=0.0)
    _assert_matches_reference(tracker, activations)


@pytest.mark.parametrize("num_frames", [1, 5, 13, 14, 30, 55, 56])
@pytest.mark.parametrize("correct", [True, False])
def test_matches_reference_viterbi_short_input(num_frames: int, correct: bool) -> None:
    """Test inputs shorter than a beat or a bar decode the same as the reference."""
    activations = _activations(num_frames, 120.0, 120.0, 4, seed=num_frames)
    tracker = DBNDownBeatTracker(beats_per_bar=[3, 4], correct=correct, threshold=0.0)
    _assert_matches_reference(tracker, activations)


@pytest.mark.parametrize("correct", [True, False])
def test_matches_reference_viterbi_short_beat_interval(correct: bool) -> None:
    """Test a tempo range whose shortest beat is under 8 frames decodes the same."""
    tracker = DBNDownBeatTracker(beats_per_bar=[3, 4], fps=20, correct=correct, threshold=0.0)
    activations = _activations(600, 150.0, 190.0, 4, seed=3, fps=20)
    _assert_matches_reference(tracker, activations)


@pytest.mark.parametrize("seed", [11, 12])
def test_matches_reference_viterbi_noisy(seed: int) -> None:
    """Test dense, noisy activations decode the same as the reference."""
    activations = _activations(1500, 124.0, 124.0, 4, seed=seed, noise=0.4)
    tracker = DBNDownBeatTracker(beats_per_bar=[3, 4])
    _assert_matches_reference(tracker, activations)


def test_empty_activations() -> None:
    """Test empty input returns no beats."""
    tracker = DBNDownBeatTracker(beats_per_bar=[4])
    result, num_beats = tracker(np.empty((0, 2), dtype=np.float64))
    assert result.shape == (0, 2)
    assert num_beats == 0


@pytest.mark.parametrize("activation", [0.0, 0.001])
def test_activations_below_threshold(activation: float) -> None:
    """Return no beats or meter when every frame is below the threshold."""
    tracker = DBNDownBeatTracker()
    result, num_beats = tracker(np.full((1500, 2), activation))
    assert result.shape == (0, 2)
    assert num_beats == 0


def test_single_downbeat_at_threshold() -> None:
    """Keep a lone qualifying downbeat at its original time."""
    tracker = DBNDownBeatTracker(threshold=0.1)
    activations = np.full((1500, 2), 0.001)
    activations[750, 1] = tracker.threshold
    result, _ = tracker(activations)
    np.testing.assert_array_equal(result, [[750 / tracker.fps, 1]])


def _activations(
    num_frames: int,
    bpm_start: float,
    bpm_end: float,
    meter: int,
    seed: int,
    fps: int = 50,
    intro: int = 0,
    outro: int = 0,
    noise: float = 0.08,
) -> NDArray[np.float64]:
    """Synthesize jittered beat/downbeat activations with optional beatless regions."""
    rng = np.random.default_rng(seed)
    beat = rng.uniform(0.0, noise, num_frames)
    downbeat = rng.uniform(0.0, noise / 2, num_frames)
    frame = float(intro)
    count = 0
    while frame < num_frames - outro:
        bpm = bpm_start + (bpm_end - bpm_start) * frame / num_frames
        center = round(frame)
        for offset, weight in ((-1, 0.3), (0, 1.0), (1, 0.35)):
            if 0 <= center + offset < num_frames - outro:
                height = weight * rng.uniform(0.5, 0.95)
                target = downbeat if count % meter == 0 else beat
                target[center + offset] = max(target[center + offset], height)
        frame += 60.0 / bpm * fps + rng.normal(0, 0.6)
        count += 1
    total = beat + downbeat
    scale = np.where(total > 0.98, 0.98 / total, 1.0)
    return np.column_stack([beat * scale, downbeat * scale])


def _assert_matches_reference(
    tracker: DBNDownBeatTracker, activations: NDArray[np.float64]
) -> None:
    """Assert the tracker output equals a dense frame-by-frame Viterbi on the same model."""
    result, num_beats = tracker(activations)
    expected, expected_num_beats = _reference_track(tracker, activations)
    assert num_beats == expected_num_beats
    np.testing.assert_array_equal(result, expected)


def _reference_track(
    tracker: DBNDownBeatTracker, activations: NDArray[np.float64]
) -> tuple[NDArray[np.float64], int]:
    """Run the tracker pipeline with the reference Viterbi in place of the kernel."""
    first = 0
    if tracker.threshold:
        above = np.nonzero(activations.max(axis=1) >= tracker.threshold)[0]
        if len(above) == 0:
            return np.empty((0, 2), dtype=np.float64), 0
        first = int(above[0])
        activations = activations[first : int(above[-1]) + 1]
    log_dens = DBNDownBeatTracker._compute_log_densities(activations, tracker.observation_lambda)

    best: tuple[NDArray[np.int64], dict[str, Any]] | None = None
    best_log_prob = -np.inf
    for hmm in tracker._hmms:
        path, log_prob = _reference_viterbi(log_dens, hmm)
        if log_prob > best_log_prob:
            best_log_prob = log_prob
            best = (path, hmm)
    assert best is not None
    path, hmm = best
    beat_numbers = hmm["positions"][path].astype(int) + 1
    if tracker.correct:
        beats = tracker._correct_beats(path.astype(np.int32), hmm, activations, beat_numbers)
    else:
        beats = np.nonzero(np.diff(beat_numbers))[0] + 1
    if len(beats) == 0:
        return np.empty((0, 2), dtype=np.float64), 0
    return (
        np.column_stack([(beats + first) / tracker.fps, beat_numbers[beats]]),
        int(hmm["num_beats"]),
    )


def _reference_viterbi(
    log_dens: NDArray[np.float32], hmm: dict[str, Any], transition_lambda: float = 100.0
) -> tuple[NDArray[np.int64], float]:
    """Decode the bar-pointer HMM state by state and frame by frame, in float32."""
    num_beats = hmm["num_beats"]
    intervals = hmm["intervals"]
    om_pointers = hmm["om_pointers"]
    num_states = len(om_pointers)
    num_intervals = len(intervals)
    states_per_beat = num_states // num_beats
    offsets = np.concatenate([[0], np.cumsum(intervals)[:-1]])
    first_states = np.arange(num_beats)[:, None] * states_per_beat + offsets[None, :]
    last_states = first_states + intervals[None, :] - 1
    is_first = np.zeros(num_states, dtype=bool)
    is_first[first_states.ravel()] = True
    within = np.nonzero(~is_first)[0]
    trans = _reference_transitions(int(intervals[0]), int(intervals[-1]), transition_lambda)
    prev_beat = (np.arange(num_beats) - 1) % num_beats

    scores = np.full(num_states, -np.log(num_states), dtype=np.float32)
    backpointers = np.empty((len(log_dens), num_beats, num_intervals), dtype=np.int64)
    for t in range(len(log_dens)):
        current = np.empty(num_states, dtype=np.float32)
        current[within] = scores[within - 1]
        # [beat, to, from]: arrive at a beat's first state from the previous beat's last states
        boundary = scores[last_states[prev_beat]][:, None, :] + trans[None, :, :]
        backpointers[t] = boundary.argmax(axis=2)
        current[first_states] = boundary.max(axis=2)
        scores = current + log_dens[t, om_pointers]

    path = np.empty(len(log_dens), dtype=np.int64)
    state = int(np.argmax(scores))
    log_prob = float(scores[state])
    for t in range(len(log_dens) - 1, -1, -1):
        path[t] = state
        if is_first[state]:
            beat, to_i = divmod(int(np.nonzero(first_states.ravel() == state)[0][0]), num_intervals)
            state = int(last_states[prev_beat[beat], backpointers[t, beat, to_i]])
        else:
            state -= 1
    return path, log_prob


def _reference_transitions(
    min_interval: int, max_interval: int, transition_lambda: float
) -> NDArray[np.float32]:
    """Tempo-change log probabilities as [to, from], -inf where madmom prunes them."""
    intervals = np.arange(min_interval, max_interval + 1, dtype=np.float64)
    ratio = intervals[np.newaxis, :] / intervals[:, np.newaxis]
    prob = np.exp(-transition_lambda * np.abs(ratio - 1.0))
    log_prob = np.log(prob / prob.sum(axis=1, keepdims=True)).astype(np.float32).T
    return np.where(log_prob > -50, log_prob, np.float32(-np.inf))
