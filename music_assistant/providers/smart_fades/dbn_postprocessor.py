"""DBN postprocessor for beat/downbeat tracking, decoded with a numba semi-Markov Viterbi."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np
from numba import njit  # shipped transitively via core dependency librosa

if TYPE_CHECKING:
    from numpy.typing import NDArray

# Finite stand-in for -inf: fastmath assumes no infinities, so -np.inf is not safe in the kernels.
NEG_INF = np.float32(-1e30)
# Transitions at or below this log probability are dropped, as in madmom.
TRANSITION_LOG_PROB_FLOOR = -50.0
# Frames decoded per block in the unrolled max-plus step; matches the 8 scalar accumulators below.
BLOCK_WIDTH = 8


class DBNDownBeatTracker:
    """
    DBN postprocessor for beat and downbeat tracking.

    Drop-in replacement for madmom's DBNDownBeatTrackingProcessor.

    :param beats_per_bar: List of time signatures to try (e.g. [3, 4]).
    :param min_bpm: Minimum tempo in BPM.
    :param max_bpm: Maximum tempo in BPM.
    :param fps: Frames per second of the input activations.
    :param transition_lambda: Tempo change penalty (higher = more stable).
    :param observation_lambda: Beat subdivision granularity.
    :param threshold: Minimum activation to consider.
    :param correct: Whether to snap beats to activation peaks.
    """

    def __init__(
        self,
        beats_per_bar: list[int] | None = None,
        min_bpm: float = 55.0,
        max_bpm: float = 215.0,
        fps: int = 50,
        transition_lambda: float = 100.0,
        observation_lambda: int = 16,
        threshold: float = 0.05,
        correct: bool = True,
    ) -> None:
        """Initialize the DBN tracker with the given parameters."""
        if beats_per_bar is None:
            beats_per_bar = [3, 4]
        self.fps = fps
        self.threshold = threshold
        self.correct = correct
        self.observation_lambda = observation_lambda

        self._hmms: list[dict[str, Any]] = []
        min_interval = round(60.0 * fps / max_bpm)
        max_interval = round(60.0 * fps / min_bpm)
        intervals = np.arange(min_interval, max_interval + 1, dtype=np.int32)
        trans_to_from, trans_lo, trans_hi, max_trans = self._build_tempo_transitions(
            min_interval, max_interval, transition_lambda
        )

        for num_beats in beats_per_bar:
            positions, _ = self._build_bar_state_space(num_beats, min_interval, max_interval)
            om_pointers = self._build_observation_model(positions, observation_lambda)
            beat_class, beat_len = self._build_beat_observations(om_pointers, intervals, num_beats)
            self._hmms.append(
                {
                    "num_beats": num_beats,
                    "positions": positions,
                    "om_pointers": om_pointers,
                    "intervals": intervals,
                    "beat_class": beat_class,
                    "beat_len": beat_len,
                    "trans_to_from": trans_to_from,
                    "trans_lo": trans_lo,
                    "trans_hi": trans_hi,
                    "max_trans": max_trans,
                    "init_log_prob": np.float32(-np.log(len(positions))),
                }
            )

        # Compile the kernel now, so the first analyzed track does not pay for it.
        if not _semi_markov_viterbi.signatures:
            self(np.full((2, 2), 0.5, dtype=np.float64))

    def __call__(self, activations: NDArray[np.float64]) -> tuple[NDArray[np.float64], int]:
        """
        Run DBN decoding on beat/downbeat activations.

        :param activations: Shape (T, 2), columns [beat_act, downbeat_act].
            Values should be probabilities in (0, 1).
        :return: Tuple of (beats, num_beats).
            beats: Shape (M, 2) array of [time_seconds, beat_position].
                beat_position is 1 for downbeats, 2..num_beats for other beats.
            num_beats: Beats per bar of the winning meter hypothesis (0 if no beats found).
        """
        if len(activations) == 0:
            return np.empty((0, 2), dtype=np.float64), 0

        # Threshold: trim leading/trailing silence
        first = 0
        if self.threshold:
            above = np.nonzero(activations.max(axis=1) >= self.threshold)[0]
            if len(above) == 0:
                return np.empty((0, 2), dtype=np.float64), 0
            first = int(above[0])
            last = int(above[-1]) + 1
            activations = activations[first:last]

        log_dens = self._compute_log_densities(activations, self.observation_lambda)
        prefix = np.zeros((3, len(log_dens) + 1), dtype=np.float64)
        np.cumsum(log_dens.T, axis=1, dtype=np.float64, out=prefix[:, 1:])

        # Run Viterbi for each meter hypothesis, pick best
        best_path = None
        best_log_prob = -np.inf
        best_hmm = self._hmms[0]

        for hmm in self._hmms:
            path, log_prob = _semi_markov_viterbi(
                prefix,
                hmm["intervals"],
                hmm["beat_class"],
                hmm["beat_len"],
                hmm["trans_to_from"],
                hmm["trans_lo"],
                hmm["trans_hi"],
                hmm["max_trans"],
                hmm["init_log_prob"],
            )
            if log_prob > best_log_prob:
                best_log_prob = log_prob
                best_path = path
                best_hmm = hmm

        assert best_path is not None
        positions = best_hmm["positions"][best_path]
        beat_numbers = positions.astype(int) + 1

        if self.correct:
            beats = self._correct_beats(best_path, best_hmm, activations, beat_numbers)
        else:
            beats = np.nonzero(np.diff(beat_numbers))[0] + 1

        if len(beats) == 0:
            return np.empty((0, 2), dtype=np.float64), 0

        beat_times = (beats + first) / self.fps
        beat_positions = beat_numbers[beats]

        return np.column_stack([beat_times, beat_positions]), int(best_hmm["num_beats"])

    @staticmethod
    def _build_bar_state_space(
        num_beats: int,
        min_interval: int,
        max_interval: int,
    ) -> tuple[NDArray[np.float32], NDArray[np.int32]]:
        """
        Build a bar-pointer state space for the given tempo range.

        Each state represents a position within a bar at a specific tempo.
        For each tempo interval i (in frames), there are i discrete positions
        per beat. A bar with B beats has B x i states for interval i.

        :param num_beats: Number of beats per bar (e.g. 4 for 4/4 time).
        :param min_interval: Minimum beat interval in frames.
        :param max_interval: Maximum beat interval in frames.
        :return: Tuple of (state_positions, state_intervals).
            state_positions: float64 array, position in bar [0, num_beats).
            state_intervals: int32 array, tempo interval for each state.
        """
        intervals_range = np.arange(min_interval, max_interval + 1)
        counts = intervals_range
        one_beat_intervals = np.repeat(intervals_range, counts)
        offsets = np.concatenate([np.arange(i, dtype=np.float32) / i for i in intervals_range])

        all_positions = np.concatenate([beat + offsets for beat in range(num_beats)]).astype(
            np.float32
        )
        all_intervals = np.tile(one_beat_intervals, num_beats)

        return all_positions, all_intervals.astype(np.int32)

    @staticmethod
    def _build_tempo_transitions(
        min_interval: int,
        max_interval: int,
        transition_lambda: float,
    ) -> tuple[NDArray[np.float32], NDArray[np.int32], NDArray[np.int32], NDArray[np.float32]]:
        """Build pruned tempo-change log probabilities and source index bounds per destination."""
        intervals = np.arange(min_interval, max_interval + 1, dtype=np.float64)
        ratio = intervals[np.newaxis, :] / intervals[:, np.newaxis]
        trans_prob = np.exp(-transition_lambda * np.abs(ratio - 1.0))
        trans_prob /= trans_prob.sum(axis=1, keepdims=True)
        trans_to_from = np.ascontiguousarray(np.log(trans_prob).astype(np.float32).T)

        kept = trans_to_from > TRANSITION_LOG_PROB_FLOOR
        trans_to_from[~kept] = NEG_INF
        lo = np.argmax(kept, axis=1).astype(np.int32)
        hi = (kept.shape[1] - np.argmax(kept[:, ::-1], axis=1)).astype(np.int32)
        return trans_to_from, lo, hi, trans_to_from.max(axis=1)

    @staticmethod
    def _build_observation_model(
        positions: NDArray[np.float32],
        observation_lambda: int = 16,
    ) -> NDArray[np.int32]:
        """
        Build observation model pointers mapping states to observation classes.

        Class 0 = no-beat, class 1 = beat, class 2 = downbeat.

        :param positions: State positions from _build_bar_state_space.
        :param observation_lambda: Beat subdivision granularity.
        :return: Array of observation class indices, one per state.
        """
        border = 1.0 / observation_lambda
        pointers = np.zeros(len(positions), dtype=np.int32)
        # Beat states: fractional position within beat < border
        frac = positions % 1.0
        pointers[frac < border] = 1
        # Downbeat states: absolute position < border (first beat of bar)
        pointers[positions < border] = 2
        return pointers

    @staticmethod
    def _build_beat_observations(
        om_pointers: NDArray[np.int32],
        intervals: NDArray[np.int32],
        num_beats: int,
    ) -> tuple[NDArray[np.int32], NDArray[np.int32]]:
        """Return each beat's observation class and its count of leading beat frames per interval."""
        per_beat = om_pointers.reshape(num_beats, -1)
        starts = np.concatenate([[0], np.cumsum(intervals)[:-1]])
        beat_len = np.add.reduceat(per_beat >= 1, starts, axis=1).astype(np.int32)
        return np.ascontiguousarray(per_beat[:, 0]), np.ascontiguousarray(beat_len)

    @staticmethod
    def _compute_log_densities(
        activations: NDArray[np.float64],
        observation_lambda: int = 16,
    ) -> NDArray[np.float32]:
        """
        Compute log observation densities from beat/downbeat activations.

        :param activations: Shape (T, 2), columns [beat_act, downbeat_act].
        :param observation_lambda: Beat subdivision granularity.
        :return: Shape (T, 3) log densities for [no-beat, beat, downbeat].
        """
        act = activations.astype(np.float32, copy=False)
        beat_act = act[:, 0]
        downbeat_act = act[:, 1]
        no_beat_act = np.maximum(1.0 - beat_act - downbeat_act, 1e-7)

        log_dens = np.empty((len(activations), 3), dtype=np.float32)
        log_dens[:, 0] = np.log(no_beat_act / (observation_lambda - 1))
        log_dens[:, 1] = np.log(np.maximum(beat_act, 1e-7))
        log_dens[:, 2] = np.log(np.maximum(downbeat_act, 1e-7))
        return log_dens

    def _correct_beats(
        self,
        path: NDArray[np.int32],
        hmm: dict[str, Any],
        activations: NDArray[np.float64],
        beat_numbers: NDArray[np.int64],
    ) -> NDArray[np.int64]:
        """Snap detected beats to activation peaks within beat regions."""
        om_pointers = hmm["om_pointers"]
        beat_range = om_pointers[path] >= 1

        transitions = np.diff(beat_range.astype(np.int32))
        idx = np.nonzero(transitions)[0] + 1

        if beat_range[0]:
            idx = np.concatenate([[0], idx])
        if beat_range[-1]:
            idx = np.concatenate([idx, [len(beat_range)]])

        if len(idx) % 2 != 0:
            idx = idx[:-1]

        beats = []
        for i in range(0, len(idx), 2):
            left, right = idx[i], idx[i + 1]
            # Find peak activation in region (sum both columns)
            region_act = activations[left:right].sum(axis=1)
            peak = int(np.argmax(region_act)) + left
            beats.append(peak)

        return np.array(beats, dtype=np.int64)


@njit(boundscheck=False, fastmath=True, cache=False, nogil=True)
def _semi_markov_viterbi(
    prefix: NDArray[np.float64],
    intervals: NDArray[np.int32],
    beat_class: NDArray[np.int32],
    beat_len: NDArray[np.int32],
    trans_to_from: NDArray[np.float32],
    trans_lo: NDArray[np.int32],
    trans_hi: NDArray[np.int32],
    max_trans: NDArray[np.float32],
    init_log_prob: np.float32,
) -> tuple[NDArray[np.int32], float]:
    """Decode the bar-pointer HMM one beat at a time; return the state path and its log prob."""
    num_frames = prefix.shape[1] - 1
    num_beats, num_intervals = beat_len.shape
    width = min(BLOCK_WIDTH, intervals[0])

    # beat_start[b, i, t]: best score entering beat b at interval i on frame t, before its frames
    beat_start = np.full((num_beats, num_intervals, num_frames), NEG_INF, dtype=np.float32)
    block = np.empty((num_beats, num_intervals, width), dtype=np.float32)

    # Every beat lasts at least intervals[0] frames, so frames within one block never feed
    # each other and the block's beat ends only read beat starts from earlier blocks.
    for t0 in range(1, num_frames, width):
        w = min(width, num_frames - t0)
        _fill_block_beat_ends(
            block,
            w,
            t0,
            prefix,
            beat_start,
            intervals,
            beat_class,
            beat_len,
            max_trans,
            init_log_prob,
        )
        _fill_block_beat_starts(block, w, t0, beat_start, trans_to_from, trans_lo, trans_hi)

    best_b, best_i, best_k, best_score = _best_final_state(
        prefix, beat_start, intervals, beat_class, beat_len, max_trans, init_log_prob
    )
    path = _backtrack(
        best_b,
        best_i,
        best_k,
        prefix,
        beat_start,
        intervals,
        beat_class,
        beat_len,
        trans_to_from,
        trans_lo,
        trans_hi,
        max_trans,
        init_log_prob,
    )
    return path, float(best_score)


@njit(boundscheck=False, fastmath=True, cache=False, nogil=True, inline="always")
def _fill_block_beat_ends(
    block: NDArray[np.float32],
    w: int,
    t0: int,
    prefix: NDArray[np.float64],
    beat_start: NDArray[np.float32],
    intervals: NDArray[np.int32],
    beat_class: NDArray[np.int32],
    beat_len: NDArray[np.int32],
    max_trans: NDArray[np.float32],
    init_log_prob: np.float32,
) -> None:
    """Fill block[b, i, k] with the best score of beat b at interval i ending on frame t0 + k - 1."""
    no_beat_prefix = prefix[0]
    for b in range(beat_len.shape[0]):
        beat_prefix = prefix[beat_class[b]]
        for i in range(beat_len.shape[1]):
            starts = beat_start[b, i]
            interval = intervals[i]
            if t0 - interval >= 1:
                # Branch-free path for every block past the first beat.
                for k in range(w):
                    start = t0 + k - interval
                    block[b, i, k] = starts[start] + _segment_score(
                        beat_prefix, no_beat_prefix, start, start + beat_len[b, i], t0 + k
                    )
            else:
                for k in range(w):
                    block[b, i, k] = _beat_end_score(
                        beat_prefix,
                        no_beat_prefix,
                        starts,
                        interval,
                        beat_len[b, i],
                        max_trans[i],
                        init_log_prob,
                        t0 + k,
                    )


@njit(boundscheck=False, fastmath=True, cache=False, nogil=True, inline="always")
def _fill_block_beat_starts(
    block: NDArray[np.float32],
    w: int,
    t0: int,
    beat_start: NDArray[np.float32],
    trans_to_from: NDArray[np.float32],
    trans_lo: NDArray[np.int32],
    trans_hi: NDArray[np.int32],
) -> None:
    """Fill beat_start for frames t0 .. t0 + w - 1 from the block's beat ends."""
    num_beats, num_intervals = beat_start.shape[0], beat_start.shape[1]
    for b in range(num_beats):
        prev_b = (b + num_beats - 1) % num_beats
        for to_i in range(num_intervals):
            lo = trans_lo[to_i]
            hi = trans_hi[to_i]
            if w == BLOCK_WIDTH:
                # Eight scalar accumulators keep the max-plus reduction in registers.
                s0 = s1 = s2 = s3 = s4 = s5 = s6 = s7 = NEG_INF
                for from_i in range(lo, hi):
                    tr = trans_to_from[to_i, from_i]
                    s0 = max(s0, block[prev_b, from_i, 0] + tr)
                    s1 = max(s1, block[prev_b, from_i, 1] + tr)
                    s2 = max(s2, block[prev_b, from_i, 2] + tr)
                    s3 = max(s3, block[prev_b, from_i, 3] + tr)
                    s4 = max(s4, block[prev_b, from_i, 4] + tr)
                    s5 = max(s5, block[prev_b, from_i, 5] + tr)
                    s6 = max(s6, block[prev_b, from_i, 6] + tr)
                    s7 = max(s7, block[prev_b, from_i, 7] + tr)
                beat_start[b, to_i, t0] = s0
                beat_start[b, to_i, t0 + 1] = s1
                beat_start[b, to_i, t0 + 2] = s2
                beat_start[b, to_i, t0 + 3] = s3
                beat_start[b, to_i, t0 + 4] = s4
                beat_start[b, to_i, t0 + 5] = s5
                beat_start[b, to_i, t0 + 6] = s6
                beat_start[b, to_i, t0 + 7] = s7
            else:
                for k in range(w):
                    best = NEG_INF
                    for from_i in range(lo, hi):
                        best = max(best, block[prev_b, from_i, k] + trans_to_from[to_i, from_i])
                    beat_start[b, to_i, t0 + k] = best


@njit(boundscheck=False, fastmath=True, cache=False, nogil=True)
def _best_final_state(
    prefix: NDArray[np.float64],
    beat_start: NDArray[np.float32],
    intervals: NDArray[np.int32],
    beat_class: NDArray[np.int32],
    beat_len: NDArray[np.int32],
    max_trans: NDArray[np.float32],
    init_log_prob: np.float32,
) -> tuple[int, int, int, np.float32]:
    """Return beat, interval, position and score of the best state on the last frame."""
    num_frames = beat_start.shape[2]
    no_beat_prefix = prefix[0]
    best_score = NEG_INF
    best_b = best_i = best_k = 0
    # Scanned in state-index order so ties resolve to the lowest state index.
    for b in range(beat_len.shape[0]):
        beat_prefix = prefix[beat_class[b]]
        for i in range(beat_len.shape[1]):
            for k in range(intervals[i]):
                start = num_frames - 1 - k
                if start >= 1:
                    split = min(start + beat_len[b, i], num_frames)
                    score = beat_start[b, i, start] + _segment_score(
                        beat_prefix, no_beat_prefix, start, split, num_frames
                    )
                else:
                    score = _initial_beat_score(
                        beat_prefix,
                        no_beat_prefix,
                        beat_len[b, i],
                        max_trans[i],
                        init_log_prob,
                        -start,
                        num_frames,
                    )
                if score > best_score:
                    best_score = score
                    best_b, best_i, best_k = b, i, k
    return best_b, best_i, best_k, best_score


@njit(boundscheck=False, fastmath=True, cache=False, nogil=True)
def _backtrack(  # noqa: PLR0913
    b: int,
    i: int,
    k: int,
    prefix: NDArray[np.float64],
    beat_start: NDArray[np.float32],
    intervals: NDArray[np.int32],
    beat_class: NDArray[np.int32],
    beat_len: NDArray[np.int32],
    trans_to_from: NDArray[np.float32],
    trans_lo: NDArray[np.int32],
    trans_hi: NDArray[np.int32],
    max_trans: NDArray[np.float32],
    init_log_prob: np.float32,
) -> NDArray[np.int32]:
    """Rebuild the state path beat by beat, ending in state (b, i, k) on the last frame."""
    num_beats, num_intervals = beat_len.shape
    num_frames = beat_start.shape[2]
    no_beat_prefix = prefix[0]
    states_per_beat = 0
    offsets = np.empty(num_intervals, dtype=np.int64)
    for interval_idx in range(num_intervals):
        offsets[interval_idx] = states_per_beat
        states_per_beat += intervals[interval_idx]

    path = np.empty(num_frames, dtype=np.int32)
    end = num_frames
    start = num_frames - 1 - k
    while True:
        base = b * states_per_beat + offsets[i]
        if start < 1:
            for t in range(end):
                path[t] = base - start + t
            return path
        for t in range(start, end):
            path[t] = base + t - start
        prev_b = (b + num_beats - 1) % num_beats
        beat_prefix = prefix[beat_class[prev_b]]
        best_from = trans_lo[i]
        best_score = NEG_INF
        for from_i in range(trans_lo[i], trans_hi[i]):
            score = trans_to_from[i, from_i] + _beat_end_score(
                beat_prefix,
                no_beat_prefix,
                beat_start[prev_b, from_i],
                intervals[from_i],
                beat_len[prev_b, from_i],
                max_trans[from_i],
                init_log_prob,
                start,
            )
            if score > best_score:
                best_score = score
                best_from = from_i
        end = start
        b, i = prev_b, best_from
        start = end - intervals[i]


@njit(boundscheck=False, fastmath=True, cache=False, nogil=True, inline="always")
def _beat_end_score(
    beat_prefix: NDArray[np.float64],
    no_beat_prefix: NDArray[np.float64],
    starts: NDArray[np.float32],
    interval: int,
    beat_len: int,
    max_trans: np.float32,
    init_log_prob: np.float32,
    end: int,
) -> np.float32:
    """Score of the best path whose beat, with beat_start row starts, ends on frame end - 1."""
    start = end - interval
    if start >= 1:
        return np.float32(
            starts[start]
            + _segment_score(beat_prefix, no_beat_prefix, start, start + beat_len, end)
        )
    return _initial_beat_score(
        beat_prefix, no_beat_prefix, beat_len, max_trans, init_log_prob, -start, end
    )


@njit(boundscheck=False, fastmath=True, cache=False, nogil=True, inline="always")
def _initial_beat_score(
    beat_prefix: NDArray[np.float64],
    no_beat_prefix: NDArray[np.float64],
    beat_len: int,
    max_trans: np.float32,
    init_log_prob: np.float32,
    pos0: int,
    end: int,
) -> np.float32:
    """Score of a beat already at position pos0 on frame 0, covering frames [0, end)."""
    # A beat starting exactly on frame 0 enters through a boundary transition.
    log_prob = init_log_prob + max_trans if pos0 == 0 else init_log_prob
    split = min(max(beat_len - pos0, 0), end)
    return log_prob + _segment_score(beat_prefix, no_beat_prefix, 0, split, end)


@njit(boundscheck=False, fastmath=True, cache=False, nogil=True, inline="always")
def _segment_score(
    beat_prefix: NDArray[np.float64],
    no_beat_prefix: NDArray[np.float64],
    start: int,
    split: int,
    end: int,
) -> np.float32:
    """Observation score of frames [start, split) as beat and [split, end) as no-beat."""
    return np.float32(
        (beat_prefix[split] - beat_prefix[start]) + (no_beat_prefix[end] - no_beat_prefix[split])
    )
