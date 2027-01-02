"""Tests for the analysis of a room correction recording."""

from __future__ import annotations

import json
import tracemalloc

import numpy as np
import pytest
import scipy.signal as sig
from scipy.fft import next_fast_len

from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.room_correction.analysis import (
    _fdw_kernels,
    _noise_issue,
    _pilot_issue,
    analyze_spot,
)
from music_assistant.helpers.room_correction.checks import (
    PILOT_SPAN_COMPENSATED_DB,
)
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    PilotGate,
    Schedule,
    ScheduleSpec,
    SpotResult,
)
from music_assistant.helpers.room_correction.stimulus import (
    build_schedule,
    sweep_duration,
    sweep_time,
)

from .common import FS, IR_N, LEAD_S, room_ir

DRIFT_PPM = 80.0
B_DELAY_N = 72
B_GAIN_DB = -4.0
MID = (FREQ_HZ >= 200) & (FREQ_HZ <= 10000)
TREBLE = (FREQ_HZ >= 4000) & (FREQ_HZ <= 8000)
WOBBLE_PERIOD_S = 5.0
RATE_PLATEAUS_PPM = (400.0, -300.0, 600.0, -500.0, 100.0, -600.0, 300.0)
ECHO_N = 3900
# how many times its recording as float64 an analysis may take at its peak
PEAK_MEMORY_RECORDINGS = 8.5


@pytest.fixture(scope="module")
def schedule() -> Schedule:
    """Return a stereo schedule with pilot tones."""
    return build_schedule(ScheduleSpec(["A", "B"]))


@pytest.fixture(scope="module")
def seat_schedule() -> Schedule:
    """Return the stereo schedule with the quieter level check sweeps."""
    return build_schedule(ScheduleSpec(["A", "B"], level_check_db=-12.0))


def _record(
    schedule: Schedule,
    gain: np.ndarray | None = None,
    speaker_gain: np.ndarray | None = None,
    treble_from_s: float | None = None,
    rate_step_at_s: float | None = None,
    quiet_bass: float = 0.0,
    b_reflection: tuple[int, float] | None = None,
    wobble_s: float = 0.0,
    roll_off_hz: float | None = None,
    drift_ppm: float = DRIFT_PPM,
) -> np.ndarray:
    """
    Play `schedule` into two rooms after LEAD_S of silence, on a phone clock `drift_ppm` fast.

    :param gain: Gain of the phone's capture path over the recording.
    :param speaker_gain: Gain inside the first speaker over the played signal.
    :param treble_from_s: When both speakers lift their treble by 4 dB, as an adaptive EQ does.
    :param rate_step_at_s: When the clock turns from `drift_ppm` fast to `drift_ppm` slow instead.
    :param quiet_bass: Share of its bass both speakers add during the quieter sweeps.
    :param b_reflection: Delay in samples after B's direct sound and level in dB of a reflection.
    :param wobble_s: How far the speakers' playback timing wanders back and forth.
    :param roll_off_hz: Below this both speakers play steeply quieter, like small speakers.
    :param drift_ppm: Parts per million the phone's clock runs fast, a divisor of a million.
    """
    played = np.concatenate([np.zeros((int(LEAD_S * FS), 2)), schedule.audio])
    if wobble_s:
        t = np.arange(len(played)) / FS
        # Interpolating at 4 times the rate keeps the treble.
        fine = sig.resample_poly(played, 4, 1, axis=0)
        t_fine = np.arange(len(fine)) / (4 * FS)
        late = t - wobble_s * np.sin(2 * np.pi * t / WOBBLE_PERIOD_S)
        played = np.column_stack([np.interp(late, t_fine, fine[:, col]) for col in range(2)])
    if speaker_gain is not None:
        played[:, 0] *= speaker_gain[: len(played)]
    if roll_off_hz is not None:
        high_pass = sig.butter(8, roll_off_hz, "highpass", fs=FS, output="sos")
        played = sig.sosfilt(high_pass, played, axis=0)
    if treble_from_s is not None:
        high = sig.sosfiltfilt(sig.butter(2, 2000, "highpass", fs=FS, output="sos"), played, axis=0)
        n0 = int((LEAD_S + treble_from_s) * FS)
        played[n0:] += 0.6 * high[n0:]
    if quiet_bass:
        low = sig.sosfiltfilt(sig.butter(2, 200, "lowpass", fs=FS, output="sos"), played, axis=0)
        for e in schedule.events:
            if e.kind == "sweep" and e.repeat == -2:
                n0 = int((LEAD_S + e.start_s) * FS)
                n1 = n0 + int((sweep_duration(schedule.spec) + 0.5) * FS)
                played[n0:n1] += quiet_bass * low[n0:n1]
    irs = [room_ir(100, 0.0), room_ir(100 + B_DELAY_N, B_GAIN_DB)]
    if b_reflection is not None:
        irs[1] += room_ir(100 + B_DELAY_N + b_reflection[0], B_GAIN_DB + b_reflection[1])
    acoustic = sum(sig.fftconvolve(played[:, col], ir) for col, ir in enumerate(irs))
    if rate_step_at_s is not None:
        n0 = int((LEAD_S + rate_step_at_s) * FS)
        rec: np.ndarray = np.concatenate(
            [
                sig.resample(part, round(len(part) * (1 + sign * drift_ppm * 1e-6)))
                for part, sign in ((acoustic[:n0], 1), (acoustic[n0:], -1))
            ]
        )
    else:
        # A length that is a multiple of 1/drift_ppm makes the resampling ratio exact.
        period = round(1e6 / drift_ppm)
        n = next_fast_len(-(-len(acoustic) // period)) * period
        padded = np.concatenate([acoustic, np.zeros(n - len(acoustic))])
        rec = sig.resample(padded, n + n // period)
    rec += 1e-4 * np.random.default_rng(0).standard_normal(len(rec))
    return rec if gain is None else rec * gain[: len(rec)]


def _flatness_db(result: SpotResult, channel: str) -> float:
    """Return the largest deviation from flat between 200 Hz and 10 kHz."""
    mag = result.channels[channel].mag_db[MID]
    return float(np.max(np.abs(mag - np.median(mag))))


def test_analysis_recovers_clock_delay_and_level(schedule: Schedule) -> None:
    """The drift, the relative delay and level, and the response come back from a recording."""
    result = analyze_spot(_record(schedule), FS, schedule)

    assert not result.issues
    assert not result.time_warped
    assert result.drift_ppm == pytest.approx(DRIFT_PPM, abs=0.05)
    assert result.marker_offset_s == pytest.approx(LEAD_S, abs=0.01)
    assert result.channels["B"].delay_s == pytest.approx(B_DELAY_N / FS, abs=10e-6)
    assert result.channels["B"].level_db == pytest.approx(B_GAIN_DB, abs=0.1)
    assert _flatness_db(result, "A") < 1.0


def test_analysis_reads_a_recording_at_another_rate_than_the_signal(schedule: Schedule) -> None:
    """A phone that records at 44.1 kHz finds the same clock, delay, level and response."""
    rec = sig.resample_poly(_record(schedule), 147, 160)

    result = analyze_spot(rec, 44100, schedule)

    assert not result.issues
    assert result.drift_ppm == pytest.approx(DRIFT_PPM, abs=0.05)
    assert result.marker_offset_s == pytest.approx(LEAD_S, abs=0.01)
    assert result.channels["B"].delay_s == pytest.approx(B_DELAY_N / FS, abs=10e-6)
    assert result.channels["B"].level_db == pytest.approx(B_GAIN_DB, abs=0.1)
    assert _flatness_db(result, "A") < 1.0


def test_analysis_times_the_direct_sound_before_a_stronger_reflection(schedule: Schedule) -> None:
    """A reflection just after the direct sound and a little louder does not move its timing."""
    result = analyze_spot(_record(schedule, b_reflection=(20, 0.5)), FS, schedule)

    assert result.channels["B"].delay_s == pytest.approx(B_DELAY_N / FS, abs=10e-6)


def test_analysis_times_a_long_schedule() -> None:
    """Markers are found on a fast clock in a noisy room's schedule with the level check."""
    long_schedule = build_schedule(
        ScheduleSpec(["A", "B"], sweep_l=1.0, level_check_db=0.0, level_check_gap_s=3.0)
    )

    # a clock this fast moves the last marker 19 ms away from its place in the schedule
    result = analyze_spot(_record(long_schedule, drift_ppm=250.0), FS, long_schedule)

    assert not result.issues
    assert result.channels["B"].delay_s == pytest.approx(B_DELAY_N / FS, abs=10e-6)


def test_analysis_follows_a_clock_rate_change_mid_run(schedule: Schedule) -> None:
    """A clock that changes its rate between two sweeps still gives a clean, timed spot."""
    sweep_end_s = next(
        e.start_s for e in schedule.events if e.kind == "sweep" and e.repeat == 1
    ) + float(sweep_time(schedule.spec, schedule.spec.f2))

    result = analyze_spot(_record(schedule, rate_step_at_s=sweep_end_s + 0.6), FS, schedule)

    assert not result.issues
    assert result.channels["B"].delay_s == pytest.approx(B_DELAY_N / FS, abs=10e-6)
    assert _flatness_db(result, "A") < 1.0


def test_one_late_marker_is_not_a_rate_change(schedule: Schedule) -> None:
    """A marker that arrives late on its own turns phase off but asks for no repeat."""
    rec = _record(schedule)
    last = max(e.start_s for e in schedule.events if e.kind == "end_marker")
    at = int((LEAD_S + last - 0.1) * FS)
    rec = np.concatenate([rec[:at], np.zeros(10), rec[at:]])

    result = analyze_spot(rec, FS, schedule)

    assert not result.phase_usable
    assert "recording_hiccup" not in [i.code for i in result.issues]


def test_three_markers_that_miss_the_clock_leave_the_spot_without_phase() -> None:
    """One speaker measured twice gives too few markers to look for a rate change."""
    schedule = build_schedule(ScheduleSpec(["A"], repeats=2))
    second = next(e.start_s for e in schedule.events if e.kind == "marker" and e.repeat == 1)
    audio = schedule.audio.reshape(len(schedule.audio), -1)[:, 0]
    played = np.concatenate([np.zeros(int(LEAD_S * FS)), audio, np.zeros(FS)])
    at = int((LEAD_S + second - 0.1) * FS)
    played = np.concatenate([played[:at], np.zeros(10), played[at:]])
    rec = sig.fftconvolve(played, room_ir(100, 0.0))
    rec += 1e-4 * np.random.default_rng(0).standard_normal(len(rec))

    result = analyze_spot(rec, FS, schedule)

    assert not result.phase_usable
    assert "recording_hiccup" not in [i.code for i in result.issues]


def test_player_that_stalls_mid_run_has_the_spot_measured_again(schedule: Schedule) -> None:
    """Sweeps that a stall moved away from the clock refuse the spot instead of failing it."""
    rec = _record(schedule)
    at = int((LEAD_S + 10.0) * FS)
    room_noise = 1e-4 * np.random.default_rng(2).standard_normal(int(0.5 * FS))
    rec = np.concatenate([rec[:at], room_noise, rec[at:]])

    result = analyze_spot(rec, FS, schedule)

    assert "recording_hiccup" in [i.code for i in result.issues]


def test_analysis_repairs_a_dropped_capture_buffer(schedule: Schedule) -> None:
    """A buffer missing from the middle of a sweep is put back, so timing and level survive."""
    rec = _record(schedule)
    sweep = next(e for e in schedule.events if e.kind == "sweep" and e.channel == "A")
    at = int((LEAD_S + sweep.start_s + 1.0) * FS)
    rec = np.concatenate([rec[:at], rec[at + 1800 :]])

    result = analyze_spot(rec, FS, schedule)

    codes = {i.code for i in result.issues}
    assert codes.isdisjoint({"recording_hiccup", "phone_moved"})
    repaired = next(i for i in result.issues if i.code == "recording_repaired")
    assert repaired.detail["gap_ms"] == [37.5]
    assert abs(repaired.detail["at_s"][0] - at / FS) < 0.02
    assert result.drift_ppm == pytest.approx(DRIFT_PPM, abs=0.05)
    assert result.channels["B"].delay_s == pytest.approx(B_DELAY_N / FS, abs=10e-6)
    assert _flatness_db(result, "A") < 1.0


def test_long_repeat_that_no_pilot_places_leaves_the_next_marker_whole() -> None:
    """Audio the capture gave twice is taken out before the marker that follows it."""
    schedule = build_schedule(ScheduleSpec(["A", "B"], pilots=False))
    rec = _record(schedule)
    sweep = next(e for e in schedule.events if e.kind == "sweep" and e.channel == "B")
    at = int((LEAD_S + sweep.start_s + 1.0) * FS)
    rec = np.concatenate([rec[:at], rec[at - int(0.24 * FS) :]])

    result = analyze_spot(rec, FS, schedule)

    repaired = next(i for i in result.issues if i.code == "recording_repaired")
    assert repaired.detail["gap_ms"] == [-240.0]
    assert result.phase_usable
    assert result.drift_ppm == pytest.approx(DRIFT_PPM, abs=0.05)
    assert result.channels["B"].delay_s == pytest.approx(B_DELAY_N / FS, abs=10e-6)


def test_drops_that_take_every_sweep_of_a_speaker_ask_for_another_recording(
    schedule: Schedule,
) -> None:
    """Drops the markers cannot place in each sweep of a speaker leave nothing to analyze."""
    rec = _record(schedule)
    sweeps = [
        e for e in schedule.events if e.kind == "sweep" and e.channel == "A" and e.repeat >= 0
    ]
    for sweep, gap in sorted(
        zip(sweeps, (960, 1920, 2880), strict=True), key=lambda s: -s[0].start_s
    ):
        at = int((LEAD_S + sweep.start_s + 1.0) * FS)
        rec = np.concatenate([rec[:at], rec[at + gap :]])

    result = analyze_spot(rec, FS, schedule)

    assert ("recording_hiccup", "repeat") in {(i.code, i.severity) for i in result.issues}
    assert not result.channels


def test_silent_recording_is_refused_with_finite_numbers(schedule: Schedule) -> None:
    """A muted microphone hears no speaker, and the result stays valid JSON."""
    result = analyze_spot(np.zeros(int(schedule.duration_s * FS)), FS, schedule)

    assert {i.code for i in result.issues} == {"speaker_not_heard"}
    json.dumps(result.to_dict(), allow_nan=False)


@pytest.mark.parametrize("cut_s", [2.0, 8.0, 12.0, 18.0, 24.5, 33.0])
def test_recording_that_ends_before_the_schedule_is_measured_again(
    schedule: Schedule, cut_s: float
) -> None:
    """A recording cut short measures no speaker, but still when the signal arrived."""
    recording = _record(schedule)[: int((LEAD_S + cut_s) * FS)]

    result = analyze_spot(recording, FS, schedule)

    assert [(i.code, i.severity) for i in result.issues] == [("recording_hiccup", "repeat")]
    assert result.channels == {}
    assert result.marker_offset_s == pytest.approx(LEAD_S, abs=0.01)


def test_recording_that_ends_before_the_first_marker_is_measured_again(schedule: Schedule) -> None:
    """Too little was recorded to tell that a speaker was not heard."""
    result = analyze_spot(_record(schedule)[: int(LEAD_S * FS)], FS, schedule)

    assert [(i.code, i.severity) for i in result.issues] == [("recording_hiccup", "repeat")]
    assert result.marker_offset_s is None


def test_recording_that_ends_in_the_last_quieter_sweep_is_measured_again(
    seat_schedule: Schedule,
) -> None:
    """A recording cut in the quieter sweep after the last marker measures no speaker."""
    last = max((e for e in seat_schedule.events if e.kind == "sweep"), key=lambda e: e.start_s)
    cut_s = LEAD_S + last.start_s + float(sweep_time(seat_schedule.spec, 1000.0))

    result = analyze_spot(_record(seat_schedule)[: int(cut_s * FS)], FS, seat_schedule)

    assert ("recording_hiccup", "repeat") in {(i.code, i.severity) for i in result.issues}
    assert result.channels == {}


@pytest.mark.parametrize("broken", [np.nan, np.inf])
def test_recording_with_a_broken_sample_is_measured_again(
    schedule: Schedule, broken: float
) -> None:
    """A sample that is no number measures no speaker and asks for another recording."""
    recording = np.zeros(int(schedule.duration_s * FS))
    recording[FS] = broken

    result = analyze_spot(recording, FS, schedule)

    assert [(i.code, i.severity) for i in result.issues] == [("recording_hiccup", "repeat")]
    json.dumps(result.to_dict(), allow_nan=False)


def test_a_speaker_measured_by_one_sweep_gives_valid_json() -> None:
    """One sweep tells no signal to noise ratio, which the result leaves out as null."""
    schedule = build_schedule(ScheduleSpec(["A", "B"], repeats=1))

    result = analyze_spot(_record(schedule), FS, schedule)

    assert np.isnan(result.channels["A"].snr_db).all()
    assert json.loads(json.dumps(result.to_dict(), allow_nan=False))["channels"]["A"]["snr_db"] == [
        None
    ] * len(FREQ_HZ[::4])


def test_spot_result_holds_only_what_the_server_writes_as_json(schedule: Schedule) -> None:
    """What a spot result hands out has plain numbers, which the server's JSON writer takes."""
    result = analyze_spot(_record(schedule), FS, schedule)

    assert json_loads(json_dumps(result.to_dict()))["marker_offset_s"] == pytest.approx(
        LEAD_S, abs=0.01
    )


def test_clipped_sweeps_are_measured_again(schedule: Schedule) -> None:
    """A recording that reaches full scale during a sweep is reported for that speaker."""
    result = analyze_spot(np.clip(_record(schedule) * 50, -1.0, 1.0), FS, schedule)

    clipping = [i for i in result.issues if i.code == "clipping"]
    assert [(i.severity, i.channel) for i in clipping] == [("repeat", "A")]


def test_analysis_masks_impulse_noise(schedule: Schedule) -> None:
    """A noise burst during one sweep is flagged and kept out of the response."""
    rec = _record(schedule)
    sweep = next(e for e in schedule.events if e.kind == "sweep" and e.channel == "A")
    at = int((LEAD_S + sweep.start_s + float(sweep_time(schedule.spec, 1000.0))) * FS)
    burst = np.random.default_rng(1).standard_normal(int(0.05 * FS))
    rec[at : at + len(burst)] += 0.5 * burst

    result = analyze_spot(rec, FS, schedule)

    flagged = [i for i in result.issues if i.code == "impulse_noise"]
    assert [i.channel for i in flagged] == ["A"]
    assert flagged[0].detail["repeats"] == [sweep.repeat]
    assert _flatness_db(result, "A") < 1.0


def test_frequencies_left_with_one_clean_repeat_get_the_noise_of_the_room(
    schedule: Schedule,
) -> None:
    """Sudden sounds in two repeats leave one, whose SNR is not read as noise free."""
    rumble = sig.sosfilt(
        sig.butter(4, 120, "lowpass", fs=FS, output="sos"),
        np.random.default_rng(1).standard_normal(len(_record(schedule))),
    )
    clean = _record(schedule) + rumble * 0.6 / np.std(rumble)
    sweeps = [
        e for e in schedule.events if e.kind == "sweep" and e.channel == "A" and e.repeat >= 0
    ]
    at_80_hz_s = float(sweep_time(schedule.spec, 80.0))
    hit = clean.copy()
    for repeat, before_s, seed in ((0, 0.1, 2), (1, 0.0, 3)):
        n0 = int((LEAD_S + sweeps[repeat].start_s + at_80_hz_s - before_s) * FS)
        n = int(0.1 * FS)
        thump = sig.sosfilt(
            sig.butter(4, 200, "lowpass", fs=FS, output="sos"),
            np.random.default_rng(seed).standard_normal(n),
        )
        hit[n0 : n0 + n] += thump / np.std(thump) * 4 * np.hanning(n)

    measured = analyze_spot(clean, FS, schedule).channels["A"]
    left_one = analyze_spot(hit, FS, schedule).channels["A"]

    band = (FREQ_HZ >= 45) & (FREQ_HZ <= 100)
    assert left_one.repeats_used == 1
    assert np.nanmax(left_one.snr_db[band]) <= np.nanmax(measured.snr_db[band])


def test_bass_thump_masks_only_the_bass(schedule: Schedule) -> None:
    """A thump in the bass while the sweep plays the midrange masks nothing the thump reached."""
    rec = _record(schedule)
    sweep = next(e for e in schedule.events if e.kind == "sweep" and e.channel == "A")
    at = int((LEAD_S + sweep.start_s + float(sweep_time(schedule.spec, 1000.0))) * FS)
    thump = sig.sosfilt(
        sig.butter(4, 90, "lowpass", fs=FS, output="sos"),
        np.random.default_rng(1).standard_normal(int(0.05 * FS)),
    )
    rec[at : at + len(thump)] += 2.0 * thump

    result = analyze_spot(rec, FS, schedule)

    assert not [i for i in result.issues if i.code == "impulse_noise"]
    assert _flatness_db(result, "A") < 1.0


def test_pilots_undo_capture_gain_drift(schedule: Schedule) -> None:
    """A capture gain that rises during the recording is traced by the pilots and undone."""
    n = int((LEAD_S + schedule.duration_s + 1) * FS)
    gain = 10 ** (np.linspace(-6, 6, n) / 20)

    result = analyze_spot(_record(schedule, gain), FS, schedule)

    assert result.pilot_gate.compensated
    assert result.channels["B"].level_db == pytest.approx(B_GAIN_DB, abs=0.3)
    assert _flatness_db(result, "A") < 1.0


def _with_noise(rec: np.ndarray, band_hz: tuple[float, float], rms: float) -> np.ndarray:
    noise = np.random.default_rng(3).standard_normal(len(rec))
    noise = sig.sosfiltfilt(sig.butter(4, band_hz, "bandpass", fs=FS, output="sos"), noise)
    noisy: np.ndarray = rec + rms * noise / np.std(noise)
    return noisy


def test_fan_noise_is_named_steady_noise_in_the_bass(schedule: Schedule) -> None:
    """A fan that buries the bass asks for a repeat and names steady noise in that band."""
    rec = _with_noise(0.1 * _record(schedule), (63, 250), 0.2)

    noisy = [i for i in analyze_spot(rec, FS, schedule).issues if i.code == "too_noisy"]

    assert noisy
    for issue in noisy:
        assert (issue.severity, issue.detail["cause"]) == ("repeat", "steady_noise")
        [[low, high]] = issue.detail["ranges_hz"]
        assert low >= 63.0
        assert high < 400.0


def test_small_speaker_in_a_quiet_room_is_kept_as_weak_speaker(schedule: Schedule) -> None:
    """A speaker that plays little in the bass is told as such and keeps its spot."""
    rec = _with_noise(0.1 * _record(schedule, roll_off_hz=350.0), (30, 16000), 0.02)

    issues = analyze_spot(rec, FS, schedule).issues

    noisy = [i for i in issues if i.code == "too_noisy"]
    assert noisy
    assert all(i.detail["cause"] == "weak_speaker" for i in noisy)
    assert not [i for i in issues if i.severity == "repeat"]


def test_noise_where_sudden_sounds_hit_is_named_sudden_sounds() -> None:
    """A too noisy band that impulse noise hit names the sudden sounds, even in a weak band."""
    band = (FREQ_HZ >= 63) & (FREQ_HZ <= 5000)
    failing = band & (FREQ_HZ < 200)
    h_avg = np.where(FREQ_HZ < 200, 1e-3, 1.0).astype(np.complex128)
    snr_db = np.where(failing, 5.0, 40.0)

    issue = _noise_issue(h_avg, snr_db, band, failing, failing & (FREQ_HZ > 100), "A")

    assert (issue.severity, issue.detail["cause"]) == ("repeat", "sudden_sounds")


def test_pilot_gate_ignores_noisy_low_pilots(schedule: Schedule) -> None:
    """Room noise that buries the low pilots does not read as gain control."""
    rec = _with_noise(0.1 * _record(schedule), (100, 300), 0.015)

    gate = analyze_spot(rec, FS, schedule).pilot_gate

    assert gate.checked
    assert gate.passed
    assert not gate.compensated


def test_pilot_gate_unchecked_when_pilots_buried(schedule: Schedule) -> None:
    """Pilots too weak to judge leave the gate unchecked and ask for more level, never refuse."""
    rec = _with_noise(0.1 * _record(schedule), (100, 12000), 0.03)

    result = analyze_spot(rec, FS, schedule)

    assert not result.pilot_gate.checked
    assert result.pilot_gate.level_increase_db > 0
    assert "gain_control_unchecked" in [i.code for i in result.issues]
    assert "gain_control_uncorrectable" not in [i.code for i in result.issues]


def test_pilot_gate_ignores_hum_beside_low_pilot(schedule: Schedule) -> None:
    """A mains hum a few Hz from a low pilot, which the noise beside the pilot misses, passes."""
    rec = 0.1 * _record(schedule)
    pilot_rms = float(np.std(rec[int((LEAD_S + 0.3) * FS) : int((LEAD_S + 0.8) * FS)]))
    hum = 0.2 * pilot_rms * np.sqrt(2) * np.sin(2 * np.pi * 146.5 * np.arange(len(rec)) / FS)

    gate = analyze_spot(rec + hum, FS, schedule).pilot_gate

    assert gate.checked
    assert gate.passed


def _record_spot(schedule: Schedule, moved_n: int, seed: int) -> np.ndarray:
    """Play `schedule` into a room with reflections, the phone `moved_n` samples off the seat."""
    played = np.concatenate([np.zeros((int(LEAD_S * FS), 2)), schedule.audio])
    rec = np.zeros(len(played) + IR_N - 1)
    reflections = [(70, 0.5), (190, 0.35), (330, 0.25)]
    for col, (delay_n, sign) in enumerate([(100, 1), (100 + B_DELAY_N, -1)]):
        h = np.zeros(IR_N)
        h[delay_n + sign * moved_n] = 1.0
        for k, (lag_n, gain) in enumerate(reflections):
            h[delay_n + lag_n + (-1) ** k * moved_n] += gain
        rec += sig.fftconvolve(
            played[:, col], sig.lfilter(*sig.butter(2, 40, "highpass", fs=FS), h)
        )
    rec += 1e-4 * np.random.default_rng(seed).standard_normal(len(rec))
    return rec


def _record_moving(schedule: Schedule, moved_n: list[int]) -> np.ndarray:
    """Record `schedule` with the phone `moved_n[k]` samples off the seat from the k-th marker on."""
    markers = [e.start_s for e in schedule.events if e.kind == "marker"]
    cuts = [int((LEAD_S + start - 0.1) * FS) for start in markers[1:]]
    takes = {n: 0.3 * _record_spot(schedule, n, seed=1) for n in set(moved_n)}
    n_rec = len(takes[moved_n[0]])
    return np.concatenate(
        [takes[n][lo:hi] for n, lo, hi in zip(moved_n, [0, *cuts], [*cuts, n_rec], strict=True)]
    )


def test_phone_that_drifts_between_sweeps_keeps_the_treble(schedule: Schedule) -> None:
    """A hand-held phone that drifts about 1 cm between sweeps keeps its treble and its spot."""
    still = analyze_spot(0.3 * _record_spot(schedule, 0, seed=1), FS, schedule)
    drifted = analyze_spot(_record_moving(schedule, [0, 0, 1, 1, 2, 2]), FS, schedule)

    assert all(i.severity == "info" for i in drifted.issues)
    assert drifted.phase_usable
    for channel in ("A", "B"):
        assert np.mean(drifted.channels[channel].mag_db[TREBLE]) == pytest.approx(
            np.mean(still.channels[channel].mag_db[TREBLE]), abs=0.5
        )


def test_speaker_whose_timing_wanders_keeps_the_spot(schedule: Schedule) -> None:
    """A speaker whose playback timing wanders within and between sweeps keeps its phase."""
    result = analyze_spot(_record(schedule, wobble_s=0.4e-3), FS, schedule)

    assert result.time_warped
    assert result.phase_usable
    assert all(i.severity == "info" for i in result.issues)
    assert _flatness_db(result, "A") < 1.0


def _record_wavering_rate(schedule: Schedule) -> np.ndarray:
    """Play `schedule` at a rate that jumps between plateaus every second, into a room with an echo."""
    played = np.concatenate([np.zeros((int(LEAD_S * FS), 2)), schedule.audio])
    rate_ppm = np.array(RATE_PLATEAUS_PPM)[(np.arange(len(played)) // FS) % len(RATE_PLATEAUS_PPM)]
    fine = sig.resample_poly(played, 4, 1, axis=0)
    t_fine = np.arange(len(fine)) / (4 * FS)
    source_t = np.cumsum(1 + rate_ppm * 1e-6) / FS
    played = np.column_stack([np.interp(source_t, t_fine, fine[:, col]) for col in range(2)])
    # The echo's comb puts dips 12 Hz apart, so each rate jump moves the high pilots' level.
    irs = [
        room_ir(delay_n, gain_db) + room_ir(delay_n + ECHO_N, gain_db - 10.0)
        for delay_n, gain_db in ((100, 0.0), (100 + B_DELAY_N, B_GAIN_DB))
    ]
    rec: np.ndarray = sum(sig.fftconvolve(played[:, col], ir) for col, ir in enumerate(irs))
    return 0.3 * rec + 1e-4 * np.random.default_rng(0).standard_normal(len(rec))


def test_speaker_with_wavering_playback_rate_is_not_taken_for_a_moving_phone(
    schedule: Schedule,
) -> None:
    """Pilot levels that jump with the speaker's playback rate are not read as phone or gain."""
    result = analyze_spot(_record_wavering_rate(schedule), FS, schedule)

    assert "speaker_rate_unsteady" in [i.code for i in result.issues]
    assert not result.pilot_gate.unsteady


def test_speaker_that_steps_its_playback_rate_keeps_its_phase(schedule: Schedule) -> None:
    """A playback rate held on plateaus is undone, so the markers fit the clock and B keeps its delay."""
    result = analyze_spot(_record_wavering_rate(schedule), FS, schedule)

    assert result.time_warped
    assert result.phase_usable
    assert result.channels["B"].delay_s == pytest.approx(B_DELAY_N / FS, abs=10e-6)


def test_pilot_gate_passes_room_getting_louder_before_the_sweeps(schedule: Schedule) -> None:
    """Noise that starts during the lead silence does not read as a noise suppressor."""
    rec = 0.1 * _record(schedule)
    onset = int((LEAD_S + 1.1) * FS)
    rec[onset:] = _with_noise(rec[onset:], (2000, 8000), 0.001)

    gate = analyze_spot(rec, FS, schedule).pilot_gate

    assert gate.checked
    assert gate.passed


def _sweep_dips(schedule: Schedule, channel: str | None, from_s: float, to_s: float) -> np.ndarray:
    """Return a dB envelope that is 1 inside `from_s` to `to_s` of each sweep of `channel`."""
    n = int((LEAD_S + schedule.duration_s + 1) * FS)
    dip = np.zeros(n)
    for e in schedule.events:
        if e.kind == "sweep" and channel in (None, e.channel):
            dip[int((LEAD_S + e.start_s + from_s) * FS) : int((LEAD_S + e.start_s + to_s) * FS)] = 1
    return dip


def test_pilot_gate_refuses_gain_moving_one_band(schedule: Schedule) -> None:
    """A gain that follows each sweep in the bass only, so one pilot moves alone, is refused."""
    rec = _record(schedule)
    bass = sig.sosfiltfilt(sig.butter(4, 200, "lowpass", fs=FS, output="sos"), rec)
    dip = 10 ** (-3.0 * _sweep_dips(schedule, None, 2.3, 3.6)[: len(rec)] / 20)

    result = analyze_spot(rec - bass + bass * dip, FS, schedule)

    assert not result.pilot_gate.passed
    assert "gain_control_uncorrectable" in [i.code for i in result.issues]


def test_swaying_phone_is_not_taken_for_a_wavering_speaker(schedule: Schedule) -> None:
    """The Doppler shift of a phone swaying 1 cm leaves gain control in the bass refused."""
    rec = _record(schedule)
    bass = sig.sosfiltfilt(sig.butter(4, 200, "lowpass", fs=FS, output="sos"), rec)
    dip = 10 ** (-3.0 * _sweep_dips(schedule, None, 2.3, 3.6)[: len(rec)] / 20)
    rec = rec - bass + bass * dip
    t = np.arange(len(rec)) / FS
    fine = sig.resample_poly(rec, 4, 1)
    swayed = np.interp(t - 0.01 * np.sin(np.pi * t) / 343.0, np.arange(len(fine)) / (4 * FS), fine)

    result = analyze_spot(swayed, FS, schedule)

    assert "gain_control_uncorrectable" in [i.code for i in result.issues]


def test_pilot_gate_reports_a_phone_that_moves_as_unsteady(schedule: Schedule) -> None:
    """Pilot levels that change from sweep to sweep, as when the phone sways, are not gain control."""
    result = analyze_spot(_record_moving(schedule, [0, 3, 3, 0, 0, 3]), FS, schedule)

    codes = [i.code for i in result.issues]
    assert result.pilot_gate.passed
    assert result.pilot_gate.unsteady
    assert not result.pilot_gate.compensated
    assert not any(code.startswith("gain_control") for code in codes)


def test_unsteady_phone_is_reported_only_with_suspected_gain_control() -> None:
    """A hand-held phone gets a note only when the gain also moved enough to suspect gain control."""
    steady_gain = PilotGate(checked=True, unsteady=True, span_db=1.0)
    moving_gain = PilotGate(checked=True, unsteady=True, span_db=3.0)

    assert _pilot_issue(steady_gain, "A", phase_usable=False) is None
    issue = _pilot_issue(moving_gain, "A", phase_usable=False)
    assert issue is not None
    assert issue.code == "phone_unsteady"


def test_pilots_fading_before_the_sweeps_are_gain_control_only_while_the_mic_holds_still() -> None:
    """Pilots that fade in the lead silence ask a moving mic to hold still and refuse a still one."""
    moving = PilotGate(checked=True, passed=False, preroll_index_db=-1.2, unsteady=True)
    still = PilotGate(checked=True, passed=False, preroll_index_db=-1.2)
    moving_with_gain_control = PilotGate(
        checked=True, passed=False, preroll_index_db=-1.2, ratio_rms_db=1.0, unsteady=True
    )

    moved = _pilot_issue(moving, "A", phase_usable=True)

    assert moved is not None
    assert (moved.code, moved.severity) == ("phone_moved", "repeat")
    for gate in (still, moving_with_gain_control):
        refused = _pilot_issue(gate, "A", phase_usable=True)
        assert refused is not None
        assert refused.code == "gain_control_uncorrectable"


def test_pilots_fading_again_at_the_same_spot_are_gain_control() -> None:
    """A moving phone whose pilots fade again at the retry of its spot is refused, not asked again."""
    moving = PilotGate(checked=True, passed=False, preroll_index_db=-1.2, unsteady=True)

    issue = _pilot_issue(moving, "A", phase_usable=True, faded_before=True)

    assert issue is not None
    assert (issue.code, issue.severity) == ("gain_control_uncorrectable", "refuse")


def test_hand_held_phone_with_steady_timing_gets_no_note() -> None:
    """A hand-held phone gets no note when the spot's timing shows it stayed in place."""
    gate = PilotGate(checked=True, unsteady=True, span_db=3.0)

    assert _pilot_issue(gate, "A", phase_usable=True) is None


def test_pilot_gate_blames_a_limiter_in_the_first_speaker_on_the_speaker(
    schedule: Schedule,
) -> None:
    """Pilots ducked only during the first speaker's own sweeps are not compensated."""
    gain = 10 ** (-4.0 * _sweep_dips(schedule, "A", 0.8, 3.8) / 20)

    result = analyze_spot(_record(schedule, speaker_gain=gain), FS, schedule)

    assert result.pilot_gate.passed
    assert result.pilot_gate.speaker_limiter
    assert not result.pilot_gate.compensated
    assert result.pilot_gate.duck_db["A"] == pytest.approx(4.0, abs=1.0)
    assert result.pilot_gate.duck_db["B"] < 1.0
    assert [(i.code, i.severity, i.channel) for i in result.issues] == [
        ("speaker_limiter", "info", "A")
    ]


@pytest.mark.parametrize(
    ("duck_db", "expected"),
    [(7.0, ("speaker_limiter", "repeat")), (4.0, ("phone_unsteady", "info"))],
)
def test_unsteady_phone_does_not_hide_a_limiter_that_flattens_the_bass(
    duck_db: float, expected: tuple[str, str]
) -> None:
    """A spot with flattened bass peaks is repeated, also when the phone moved as well."""
    gate = PilotGate(
        checked=True,
        unsteady=True,
        span_db=duck_db,
        speaker_limiter=True,
        duck_db={"A": duck_db, "B": 0.2},
    )

    issue = _pilot_issue(gate, "A", phase_usable=False)

    assert issue is not None
    assert (issue.code, issue.severity) == expected


@pytest.mark.parametrize("limiter_db", [6.5, 9.0])
def test_limiter_that_flattens_the_bass_is_found_on_a_moving_phone(
    schedule: Schedule, limiter_db: float
) -> None:
    """The recording of a moving phone still shows how far the speaker turned itself down."""
    moving = _record_moving(schedule, [0, 3, 3, 0, 0, 3])
    # only the first speaker plays during its sweeps, so its gain is the recording's
    gain = 10 ** (-limiter_db * _sweep_dips(schedule, "A", 0.8, 3.8)[: len(moving)] / 20)

    result = analyze_spot(moving * gain, FS, schedule)

    assert result.pilot_gate.unsteady
    assert result.pilot_gate.duck_db["A"] >= 6.0
    assert ("speaker_limiter", "repeat") in [(i.code, i.severity) for i in result.issues]


def test_pilot_gate_compensates_a_phone_gain_that_follows_every_sweep(schedule: Schedule) -> None:
    """Pilots ducked during both speakers' sweeps come from the phone and are undone."""
    gain = 10 ** (-4.0 * _sweep_dips(schedule, None, 0.8, 3.8) / 20)

    result = analyze_spot(_record(schedule, gain=gain), FS, schedule)

    assert result.pilot_gate.compensated
    assert not result.pilot_gate.speaker_limiter
    assert _flatness_db(result, "A") < 1.0


def test_quieter_sweep_finds_a_bass_that_depends_on_level(seat_schedule: Schedule) -> None:
    """Bass that differs between the two sweep levels is reported and loses confidence there."""
    linear = analyze_spot(_record(seat_schedule), FS, seat_schedule)
    shaped = analyze_spot(_record(seat_schedule, quiet_bass=1.0), FS, seat_schedule)

    low, mid = FREQ_HZ < 150, (FREQ_HZ > 500) & (FREQ_HZ < 8000)
    assert "level_dependent" not in [i.code for i in linear.issues]
    # the quieter sweep is compared at the level the schedule played it at
    assert linear.channels["A"].quiet_gain_db == pytest.approx(0.0, abs=0.3)
    assert linear.channels["A"].linearity is not None
    assert linear.channels["A"].linearity.min() > 0.9
    issues = [i for i in shaped.issues if i.code == "level_dependent"]
    assert [i.channel for i in issues] == ["A", "B"]
    assert all(i.detail["ranges_hz"][-1][1] < 300 for i in issues)
    assert shaped.channels["A"].linearity is not None
    assert shaped.channels["A"].linearity[low].min() < 0.3
    assert shaped.channels["A"].linearity[mid].min() > 0.9


@pytest.mark.parametrize("ahead_s", [0.2, 2.0], ids=["just before", "in the silence"])
@pytest.mark.parametrize("moved_n", [24, 144], ids=["17 cm", "1 m"])
def test_phone_moved_before_the_quieter_sweeps_is_not_a_level_dependent_speaker(
    moved_n: int, ahead_s: float
) -> None:
    """A response that changed as the phone moved away tells nothing of the speaker's bass."""
    schedule = build_schedule(ScheduleSpec(["A", "B"], level_check_db=0.0, level_check_gap_s=3.0))
    first_check = min(e.start_s for e in schedule.events if e.kind == "sweep" and e.repeat == -2)
    n = int((LEAD_S + first_check - ahead_s) * FS)
    volume = np.ones(int((LEAD_S + schedule.duration_s + 2.0) * FS))
    volume[int((LEAD_S + first_check - 2.4) * FS) :] = 10 ** (-10 / 20)
    here = _record(schedule, gain=volume)
    bass_moved = _record(schedule, gain=volume, quiet_bass=1.0)
    # further from both speakers, where the room gives more bass
    away = np.concatenate([np.zeros(moved_n), bass_moved[:-moved_n]])

    result = analyze_spot(np.concatenate([here[:n], away[n:]]), FS, schedule)

    assert not result.refused
    assert "level_dependent" not in [issue.code for issue in result.issues]
    assert [channel.linearity for channel in result.channels.values()] == [None, None]


def test_quieter_sweep_played_by_a_lower_volume_compares_only_the_shape() -> None:
    """A volume drop before the level check is no capture gain or bass change, only its size counts."""
    schedule = build_schedule(ScheduleSpec(["A", "B"], level_check_db=0.0, level_check_gap_s=3.0))
    first_check = min(e.start_s for e in schedule.events if e.repeat == -2)
    gain = np.ones(int((LEAD_S + schedule.duration_s + 2.0) * FS))
    gain[int((LEAD_S + first_check - 2.0) * FS) :] = 10 ** (-10 / 20)

    result = analyze_spot(_record(schedule, gain=gain), FS, schedule)

    assert result.issues == []
    assert not result.pilot_gate.compensated
    assert result.channels["A"].linearity is not None
    assert result.channels["A"].linearity.min() > 0.9
    assert result.channels["A"].quiet_gain_db == pytest.approx(-10.0, abs=0.3)


def test_cough_during_the_quieter_sweep_is_not_a_level_dependent_speaker(
    seat_schedule: Schedule,
) -> None:
    """A burst during the quieter sweep stays out of the level check, which still finds the bass."""
    rec = _record(seat_schedule, quiet_bass=1.0) / 2
    sweep = next(
        e for e in seat_schedule.events if e.kind == "sweep" and e.channel == "B" and e.level_db < 0
    )
    at = int((LEAD_S + sweep.start_s + float(sweep_time(seat_schedule.spec, 3000.0)) - 0.1) * FS)
    n = int(0.6 * FS)
    cough = sig.sosfilt(
        sig.butter(2, [150, 5000], "bandpass", fs=FS, output="sos"),
        np.random.default_rng(1).standard_normal(n),
    )
    rec[at : at + n] += 0.2 * cough * np.hanning(n) ** 0.5 / np.sqrt(np.mean(cough**2))

    result = analyze_spot(rec, FS, seat_schedule)

    issues = [i for i in result.issues if i.code == "level_dependent"]
    assert [i.channel for i in issues] == ["A", "B"]
    assert all(i.detail["ranges_hz"][-1][1] < 300 for i in issues)
    assert result.channels["B"].linearity is not None
    assert result.channels["B"].linearity[(FREQ_HZ > 500) & (FREQ_HZ < 8000)].min() > 0.9


def test_speaker_that_retunes_mid_run_is_reported_and_not_compensated(
    schedule: Schedule,
) -> None:
    """A treble lift between two repeats is a changed speaker, not a capture gain to undo."""
    switch_s = next(e.start_s for e in schedule.events if e.kind == "sweep" and e.repeat == 1)

    result = analyze_spot(_record(schedule, treble_from_s=switch_s + 0.5), FS, schedule)

    changed = [i for i in result.issues if i.code == "speaker_changed"]
    assert [i.channel for i in changed] == ["A", "B"]
    assert all(i.detail["ranges_hz"][0][0] > 1500 for i in changed)
    assert not result.pilot_gate.speaker_limiter
    assert result.pilot_gate.span_db > PILOT_SPAN_COMPENSATED_DB
    assert not result.pilot_gate.compensated
    assert "gain_control_compensated" not in [i.code for i in result.issues]


def test_room_noise_in_the_bass_is_not_a_changed_speaker(schedule: Schedule) -> None:
    """Bass that room noise moves from repeat to repeat is not reported as a re-tuned speaker."""
    rec = _record(schedule) / 2
    rumble = sig.sosfilt(
        sig.butter(4, [60, 200], "bandpass", fs=FS, output="sos"),
        np.random.default_rng(1).standard_normal(len(rec)),
    )
    rec += 0.075 * rumble / np.sqrt(np.mean(rumble**2))

    result = analyze_spot(rec, FS, schedule)

    assert "speaker_changed" not in [i.code for i in result.issues]


def test_analysis_peak_memory_stays_a_few_times_the_recording(schedule: Schedule) -> None:
    """An analysis takes no more memory at its peak than a few times its recording."""
    if tracemalloc.is_tracing():
        pytest.skip("tracemalloc is in use by another measurement")
    rec = _record(schedule).astype(np.float32)
    # held for as long as the process lives, so no part of what one analysis takes
    _fdw_kernels(FS)
    tracemalloc.start()
    try:
        result = analyze_spot(rec, FS, schedule)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert not result.issues
    assert peak < PEAK_MEMORY_RECORDINGS * rec.size * np.dtype(np.float64).itemsize
