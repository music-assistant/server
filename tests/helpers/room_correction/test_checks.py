"""Tests for the checks of a room correction recording: quiet room, level step and live level."""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pytest
import scipy.signal as sig

from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.room_correction.checks import (
    STEP_BAND_HZ,
    level_step_check,
    live_level_check,
    quiet_check,
)
from music_assistant.helpers.room_correction.models import Schedule
from music_assistant.helpers.room_correction.stimulus import (
    LEAD_SILENCE_S,
    LEVEL_STEP_S,
    build_level_step,
    build_live_noise,
)

from .common import FS, LEAD_S, room_ir


def test_quiet_check_ignores_the_tap_that_starts_it() -> None:
    """A tap at the start of the quiet check is not noise, a knock later on is."""
    noise = 1e-4 * np.random.default_rng(2).standard_normal(3 * FS)
    tap = np.zeros(3 * FS)
    tap[int(0.1 * FS) : int(0.12 * FS)] = 0.1
    knock = np.roll(tap, int(1.5 * FS))

    assert not quiet_check(noise + tap, FS).issues
    assert [i.code for i in quiet_check(noise + knock, FS).issues] == ["sudden_sound"]


def test_quiet_check_hears_a_knock_over_an_input_offset() -> None:
    """A constant offset of the microphone input is no noise that could hide a knock."""
    rng = np.random.default_rng(2)
    noise = 1e-4 * rng.standard_normal(3 * FS)
    knock = np.zeros(3 * FS)
    knock[int(1.5 * FS) : int(1.55 * FS)] = 0.01 * rng.standard_normal(int(0.05 * FS))

    check = quiet_check(noise + knock + 0.005, FS)

    assert [i.code for i in check.issues] == ["sudden_sound"]
    assert check.noise_dbfs == pytest.approx(quiet_check(noise, FS).noise_dbfs, abs=0.5)


@pytest.mark.parametrize("seconds", [0.0, 0.44, 0.6])
def test_quiet_check_refuses_a_recording_too_short_to_judge(seconds: float) -> None:
    """Less than half a second after the skipped start is no quiet check."""
    check = quiet_check(np.zeros(int(seconds * FS)), FS)

    assert [(i.code, i.severity) for i in check.issues] == [("recording_hiccup", "repeat")]


def test_quiet_check_tells_a_knock_from_lasting_noise() -> None:
    """One knock is a sudden sound that leaves the noise floor as it was, talking is noise."""
    rng = np.random.default_rng(3)
    quiet = 1e-4 * rng.standard_normal(3 * FS)
    knock = quiet.copy()
    at, knock_n, word_n = int(1.5 * FS), int(0.05 * FS), int(0.3 * FS)
    knock[at : at + knock_n] += 0.1 * rng.standard_normal(knock_n)
    talk = quiet.copy()
    for start in (0.8, 1.6, 2.4):
        talk[int(start * FS) : int(start * FS) + word_n] += 0.01 * rng.standard_normal(word_n)

    clean, knocked = quiet_check(quiet, FS), quiet_check(knock, FS)

    assert [i.code for i in knocked.issues] == ["sudden_sound"]
    assert abs(knocked.noise_dbfs - clean.noise_dbfs) < 1.0
    for band, level in clean.band_dbfs.items():
        assert abs(knocked.band_dbfs[band] - level) < 1.0
    assert [i.code for i in quiet_check(talk, FS).issues] == ["too_noisy"]


@pytest.mark.parametrize("broken", [np.nan, np.inf])
def test_checks_refuse_a_recording_with_a_broken_sample(
    level_step: Schedule, broken: float
) -> None:
    """A sample that is no number refuses every check, without a result that is no number."""
    step = np.zeros(int(level_step.duration_s * FS))
    quiet = np.zeros(2 * FS)
    step[FS] = quiet[FS] = broken

    results: list[Any] = [level_step_check(step, FS, level_step), quiet_check(quiet, FS)]

    for result in results:
        assert [(i.code, i.severity) for i in result.issues] == [("recording_hiccup", "repeat")]
        json.dumps(result.to_dict(), allow_nan=False)
    assert live_level_check(quiet, step, FS).hint == "not_heard"


@pytest.fixture(scope="module")
def level_step() -> Schedule:
    """Return the level step schedule."""
    return build_level_step(FS)


def _record_level_step(
    level_step: Schedule,
    noise_db: float,
    compression: float = 1.0,
    lead_noise_db: float = 0.0,
    quiet_bass: float = 0.0,
) -> np.ndarray:
    """
    Record the level step after LEAD_S of silence, with band noise below the loudest step.

    :param noise_db: Noise level relative to the loudest step, in the step band.
    :param compression: Ratio by which the capture compresses the step levels.
    :param lead_noise_db: How much louder the noise is in the lead silence than later.
    :param quiet_bass: Share of its bass added to every quieter step, as a loudness curve does.
    """
    gain_db = np.zeros(len(level_step.audio))
    quiet = np.zeros(len(level_step.audio))
    for event in level_step.events:
        if event.kind == "noise_step":
            start = round(event.start_s * FS)
            gain_db[start : start + round(LEVEL_STEP_S * FS)] = -event.level_db * (
                1 - 1 / compression
            )
            quiet[start : start + round(LEVEL_STEP_S * FS)] = event.level_db < 0
    played = level_step.audio[:, 0] * 10 ** (gain_db / 20)
    bass = sig.sosfiltfilt(sig.butter(2, 200, "lowpass", fs=FS, output="sos"), played)
    played = played + quiet_bass * quiet * bass
    rec = np.concatenate([np.zeros(int(LEAD_S * FS)), sig.fftconvolve(played, room_ir(100, 0.0))])
    band = sig.butter(4, STEP_BAND_HZ, "bandpass", fs=FS, output="sos")
    loud = next(e for e in level_step.events if e.kind == "noise_step" and e.level_db == 0.0)
    start = int((LEAD_S + loud.start_s + 0.5) * FS)
    loud_rms = float(np.std(sig.sosfiltfilt(band, rec[start : start + FS])))
    noise = sig.sosfiltfilt(band, np.random.default_rng(4).standard_normal(len(rec)))
    noise *= loud_rms * 10 ** (noise_db / 20) / np.std(noise)
    noise[: int((LEAD_S + LEAD_SILENCE_S) * FS)] *= 10 ** (lead_noise_db / 20)
    noisy: np.ndarray = rec + noise
    return noisy


@pytest.mark.parametrize("seconds", [0.0, 3.0, 6.0])
def test_level_step_refuses_a_recording_that_ends_early(
    level_step: Schedule, seconds: float
) -> None:
    """A level step recording without every step is refused, as one that starts late is."""
    rec = _record_level_step(level_step, noise_db=-40.0)

    cut = level_step_check(rec[: int(seconds * FS)], FS, level_step)
    late = level_step_check(rec[: int((LEAD_S + level_step.duration_s - 1.0) * FS)], FS, level_step)

    for check in (cut, late):
        assert [(i.code, i.severity) for i in check.issues] == [("recording_hiccup", "repeat")]
        assert not check.gain_control_checked


def test_level_step_reports_a_step_that_clips(level_step: Schedule) -> None:
    """A recording that reaches full scale during a step is to be measured again."""
    rec = np.clip(_record_level_step(level_step, noise_db=-40.0) * 50, -1.0, 1.0)

    check = level_step_check(rec, FS, level_step)

    assert ("clipping", "repeat") in {(i.code, i.severity) for i in check.issues}


def test_level_step_passes_linear_capture_near_noise(level_step: Schedule) -> None:
    """Quiet steps near the noise floor do not read as gain control when the noise level moves."""
    rec = _record_level_step(level_step, noise_db=-21.0, lead_noise_db=2.0)

    check = level_step_check(rec, FS, level_step)

    assert check.gain_control_checked
    assert not check.gain_control_detected


def test_level_step_reads_a_recording_at_another_rate_than_the_signal(level_step: Schedule) -> None:
    """A phone that records at 44.1 kHz gives every step the level it has at 48 kHz."""
    rec = 0.5 * _record_level_step(level_step, noise_db=-40.0)

    check = level_step_check(sig.resample_poly(rec, 147, 160), 44100, level_step)

    same = level_step_check(rec, FS, level_step)
    played = [e.level_db for e in level_step.events if e.kind == "noise_step"]
    assert not check.issues
    assert check.step_db == pytest.approx(played, abs=0.3)
    assert check.step_db == pytest.approx(same.step_db, abs=0.02)
    assert check.step_snr_db == pytest.approx(same.step_snr_db, abs=0.2)
    assert check.marker_offset_s == pytest.approx(LEAD_S + 100 / FS, abs=0.002)
    assert check.gain_control_checked
    assert not check.gain_control_detected


def test_level_step_reports_how_late_the_signal_arrived(level_step: Schedule) -> None:
    """The marker offset is the silence before the signal plus the room's direct sound delay."""
    rec = _record_level_step(level_step, noise_db=-40.0)

    check = level_step_check(rec, FS, level_step)

    assert check.marker_offset_s == pytest.approx(LEAD_S + 100 / FS, abs=0.002)


def test_level_step_cut_after_its_marker_reports_how_late_the_signal_arrived(
    level_step: Schedule,
) -> None:
    """A recording that ends before the last step keeps the offset of the marker it holds."""
    rec = _record_level_step(level_step, noise_db=-40.0)
    cut = rec[: int((LEAD_S + level_step.duration_s - 1.0) * FS)]

    check = level_step_check(cut, FS, level_step)

    assert check.marker_offset_s == pytest.approx(LEAD_S + 100 / FS, abs=0.002)


def test_level_step_puts_no_pilot_on_the_bin_of_a_room_mode(level_step: Schedule) -> None:
    """A pilot near a ringing room mode is picked off the mode, where its sweeps still show it."""
    t = np.arange(2 * FS) / FS
    mode = np.zeros(len(t))
    mode[0] = 1.0
    mode += 2.7 * 6.91 / (0.8 * FS) * np.exp(-6.91 * t / 0.8) * np.cos(2 * np.pi * 151.0 * t)
    rec = sig.fftconvolve(_record_level_step(level_step, noise_db=-40.0), mode)

    check = level_step_check(rec, FS, level_step)

    # 152.34 Hz is the Welch bin that holds the mode
    assert check.pilot_freqs["a_low"] == pytest.approx(146.48, abs=0.01)


def test_level_step_reports_a_bass_that_grows_at_quiet_levels(level_step: Schedule) -> None:
    """A chain that lifts the bass of the quiet steps reports which band depends on the level."""
    linear = level_step_check(_record_level_step(level_step, noise_db=-50.0), FS, level_step)
    shaped = level_step_check(
        _record_level_step(level_step, noise_db=-50.0, quiet_bass=1.0), FS, level_step
    )

    assert "level_dependent" not in [i.code for i in linear.issues]
    issue = next(i for i in shaped.issues if i.code == "level_dependent")
    assert issue.detail["ranges_hz"] == [[88.4, 176.8]]
    assert issue.detail["shape_db"] > 2.0
    assert json_loads(json_dumps(issue.detail)) == issue.detail


def test_level_step_flags_compressed_steps(level_step: Schedule) -> None:
    """Steps well above the noise that read too loud are flagged as gain control."""
    rec = _record_level_step(level_step, noise_db=-50.0, compression=2.0)

    check = level_step_check(rec, FS, level_step)

    assert check.gain_control_detected


def test_level_step_keeps_the_default_level_when_nothing_was_heard(level_step: Schedule) -> None:
    """A phone check that did not hear the speaker leaves the sweeps at their default level."""
    rec = 1e-4 * np.random.default_rng(6).standard_normal(len(level_step.audio) + int(LEAD_S * FS))
    rec[100] = 0.5

    check = level_step_check(rec, FS, level_step)

    assert "speaker_not_heard" in [i.code for i in check.issues]
    assert check.sweep_level_offset_db == 0.0


def test_level_step_lowers_the_sweeps_at_most_20_db(level_step: Schedule) -> None:
    """A capture path that gates the room noise to digital silence still gets audible sweeps."""
    rec = _record_level_step(level_step, noise_db=-40.0)
    rec[: int((LEAD_S + LEAD_SILENCE_S) * FS)] = 0.0

    check = level_step_check(rec, FS, level_step)

    assert check.sweep_level_offset_db >= -20.0


def test_live_level_tells_a_silent_speaker_from_a_quiet_one() -> None:
    """Noise alone reads as not heard, a speaker a few dB over the noise reads as too quiet."""
    room = 1e-3 * np.random.default_rng(5).standard_normal(4 * FS)
    played = build_live_noise(FS, 2.0)
    played *= np.std(room[:FS]) / np.std(played)
    recording = room[2 * FS :]

    silent = live_level_check(room[: 2 * FS], recording, FS)
    quiet = live_level_check(room[: 2 * FS], recording + 3 * played, FS)

    assert silent.hint == "not_heard"
    assert quiet.hint == "too_quiet"


def _silent_floor(kind: str) -> np.ndarray:
    """Return a floor that holds no room noise: nothing, zeros, an input offset or one knock."""
    floor = np.zeros(0 if kind == "empty" else FS)
    if kind == "offset":
        floor += 0.01
    if kind == "knock":
        floor[FS // 2 : FS // 2 + 480] = 0.1
    return floor


@pytest.mark.parametrize("floor", ["empty", "digital_silence", "offset", "knock"])
def test_live_level_without_room_noise_to_compare_with_is_not_heard(floor: str) -> None:
    """A floor without any noise is no proof that barely audible noise stands out of the room."""
    played = build_live_noise(FS, 2.0)
    played *= 10 ** (-90 / 20) / np.std(played)

    level = live_level_check(_silent_floor(floor), played, FS)

    assert (level.snr_db, level.hint) == (0.0, "not_heard")


def test_live_level_is_too_quiet_when_room_rumble_covers_the_bass() -> None:
    """Rumble that buries the speaker's bass reads as too quiet, not as a speaker without bass."""
    rng = np.random.default_rng(5)
    rumble = sig.sosfilt(
        sig.butter(4, [90, 180], "bandpass", fs=FS, output="sos"), rng.standard_normal(4 * FS)
    )
    room = 1e-3 * rng.standard_normal(4 * FS) + 0.1 * rumble / np.std(rumble)
    played = build_live_noise(FS, 2.0)
    played *= 30e-3 / np.std(played)

    level = live_level_check(room[: 2 * FS], room[2 * FS :] + played, FS)

    assert level.hint == "too_quiet"


def test_live_level_asks_no_more_volume_for_a_weak_125_hz_octave() -> None:
    """A speaker loud enough from 250 Hz up reads as good while its 125 Hz octave is under target."""
    room = 1e-3 * np.random.default_rng(5).standard_normal(4 * FS)
    room += 8 * sig.sosfilt(sig.butter(1, 200, "lowpass", fs=FS, output="sos"), room)
    played = build_live_noise(FS, 2.0)
    played = sig.sosfilt(sig.butter(4, 200, "highpass", fs=FS, output="sos"), played)
    played *= 20 * np.std(room[:FS]) / np.std(played)

    level = live_level_check(room[: 2 * FS], room[2 * FS :] + played, FS)

    assert level.hint == "good"


def test_live_level_judges_a_small_speaker_by_what_it_plays() -> None:
    """A speaker without bass, loud above it, reads as good, also with a knock in the room sample."""
    room = 1e-3 * np.random.default_rng(5).standard_normal(4 * FS)
    played = build_live_noise(FS, 2.0)
    played = sig.sosfilt(sig.butter(4, 300, "highpass", fs=FS, output="sos"), played)
    played *= 30 * np.std(room[:FS]) / np.std(played)
    floor = room[: 2 * FS].copy()
    floor[FS : FS + FS // 50] += 0.3

    level = live_level_check(floor, room[2 * FS :] + played, FS)

    assert level.hint == "good"


def test_level_step_unchecked_when_steps_buried(level_step: Schedule) -> None:
    """With every quieter step buried in noise, the self-test stays unchecked, not detected."""
    rec = _record_level_step(level_step, noise_db=-9.0)

    check = level_step_check(rec, FS, level_step)

    assert not check.gain_control_checked
    assert not check.gain_control_detected
