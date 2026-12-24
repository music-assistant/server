"""Tests for the results the room correction controller designs from a measurement."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import numpy as np
import pytest
from music_assistant_models.room_correction import RoomCorrectionVariant

from music_assistant.controllers.room_correction.engine import (
    DesignOptions,
    RoomCorrectionEngine,
    StepResult,
    VersionDesign,
    is_quick,
)
from music_assistant.controllers.room_correction.engine import RoomResult as EngineResult
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.room_correction.combine import (
    QUICK_RESULT_HI_HZ,
)
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    ChannelResult,
    PilotGate,
    RoomChannel,
    RoomResult,
    SpotResult,
)
from music_assistant.helpers.room_correction.target import (
    TargetCurve,
    biquad_db,
    sound_target,
)
from tests.helpers.room_correction.common import FS
from tests.helpers.room_correction.test_combine import _spot
from tests.helpers.room_correction.test_fir import _stereo_room
from tests.helpers.room_correction.test_target import _sloped_room

OFF = RoomCorrectionVariant.OFF


PARAMETRIC = RoomCorrectionVariant.PARAMETRIC


DETAILED = RoomCorrectionVariant.DETAILED


BASS_TIMING = RoomCorrectionVariant.BASS_TIMING


def test_seat_session_without_seat_spot_weighs_spots_alike() -> None:
    """When the seat spot was not measured, no other spot of a seat session takes its weight."""
    bass = FREQ_HZ < 200
    spots = {
        index: StepResult({}, [], _spot(np.where(bass, 10 * np.log10(p), 0.0)))
        for index, p in ((1, 2.0), (2, 1.0), (3, 1.0))
    }

    room = RoomCorrectionEngine().compute_result(spots, None, "seat")

    data = room.data
    before = np.array(data.channels["A"].before_db)[np.array(data.freq_hz) < 150]
    assert before == pytest.approx(10 * np.log10((2 + 1 + 1) / 3), abs=1e-3)


def test_spots_without_usable_phase_offer_only_level_variants() -> None:
    """Spots whose timing moved between repeats still give the level versions, without the timing ones."""
    spots = {
        index: StepResult({}, [], replace(_spot(np.full(len(FREQ_HZ), -30.0)), phase_usable=False))
        for index in range(3)
    }

    room = RoomCorrectionEngine().compute_result(spots, None, "seat")

    assert not room.data.phase_usable
    assert list(room.designs) == [OFF, PARAMETRIC, DETAILED]
    assert room.data.timing is None


def test_one_spot_corrects_only_the_bass() -> None:
    """A single spot fixes a bass mode but leaves alone what it cannot tell from the seat."""
    mag = (
        biquad_db("peak", 50, 12, 5, FREQ_HZ, FS)
        + biquad_db("peak", 1000, 6, 2, FREQ_HZ, FS)
        + biquad_db("peak", 2500, -8, 1, FREQ_HZ, FS)
        - 30.0
    )

    spots = {0: StepResult({}, [], _spot(mag))}

    room = RoomCorrectionEngine().compute_result(spots, None, "seat")

    peq = room.designs[PARAMETRIC]
    assert is_quick(room.data.spots, DesignOptions())
    assert peq.corrected_range_hz is not None
    assert peq.corrected_range_hz[1] <= QUICK_RESULT_HI_HZ
    assert all(band.frequency < QUICK_RESULT_HI_HZ for band in peq.peq_bands)
    assert any(40 <= band.frequency <= 63 and band.gain < -3 for band in peq.peq_bands)


def test_corrected_range_reports_a_band_left_unchanged() -> None:
    """A band the spots do not trust inside the range is reported between the frequencies around it."""
    confidence = np.where((FREQ_HZ > 1000) & (FREQ_HZ < 2000), 0.1, 1.0)
    channel = RoomChannel(np.zeros(len(FREQ_HZ)), confidence, 0.0, 0.0)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])

    designs = RoomCorrectionEngine()._result(room, "native", []).designs

    assert designs[OFF].corrected_range_hz is None
    [[low, high]] = designs[PARAMETRIC].unchanged_ranges_hz
    assert 900 < low <= 1000
    assert 2000 <= high < 2200


def test_after_offset_meets_the_measured_curve_outside_the_corrected_range() -> None:
    """The headroom for a bass lift moves the whole response down, the offset takes it back out."""
    mag = biquad_db("peak", 120, -6, 1, FREQ_HZ, FS)
    channel = RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])
    result = RoomCorrectionEngine()._result(room, "native", [])
    above = np.array(result.data.freq_hz) > 8000
    before = np.array(result.data.channels["A"].before_db)[above]

    design = result.designs[PARAMETRIC]

    assert design.after_offset_db["A"] < -2
    np.testing.assert_allclose(
        design.after_db["A"][above] - design.after_offset_db["A"], before, atol=0.05
    )


def test_full_range_corrects_above_the_bass_from_one_spot() -> None:
    """With full range, a single spot also fixes what lies above the bass."""
    mag = biquad_db("peak", 2500, 8, 2, FREQ_HZ, FS) - 30.0
    spots = {0: StepResult({}, [], _spot(mag))}

    engine = RoomCorrectionEngine()
    room = engine.compute_result(spots, None, "seat")

    options = DesignOptions(full_range=True)
    peq = engine.design_versions(room.state, [PARAMETRIC], TargetCurve(), options)[PARAMETRIC]
    assert not is_quick(room.data.spots, options)
    assert any(1600 <= band.frequency <= 4000 for band in peq.peq_bands)


def test_strong_correction_fixes_what_the_measurement_is_unsure_about() -> None:
    """Strong correction cuts a deep peak the spots heard over little noise, the default leaves it."""
    mag = biquad_db("peak", 400, 8, 4, FREQ_HZ, FS) - 30.0
    spots = {i: StepResult({}, [], _spot(mag)) for i in range(3)}
    for step in spots.values():
        step.handle.channels["A"].snr_db = np.where((FREQ_HZ > 300) & (FREQ_HZ < 600), 14.0, 40.0)
    engine = RoomCorrectionEngine()
    room = engine.compute_result(spots, None, "seat")
    options = DesignOptions(strong_correction=True)

    default = _cut_db(room, room.designs[DETAILED], 360, 440)
    strong = _cut_db(
        room,
        engine.design_versions(room.state, [DETAILED], TargetCurve(), options)[DETAILED],
        360,
        440,
    )

    assert default > -2
    assert strong < -4.5


def test_phone_treble_rise_is_left_alone() -> None:
    """A treble rise in a phone measurement is barely corrected, since phone mics read high there."""
    mag = biquad_db("peak", 9000, 10, 1.5, FREQ_HZ, FS) - 30.0
    spots = {i: StepResult({}, [], _spot(mag)) for i in range(3)}

    room = RoomCorrectionEngine().compute_result(spots, None, "seat")

    freq_hz = np.array(room.data.freq_hz)
    change_db = room.designs[DETAILED].after_db["A"] - np.array(room.data.channels["A"].before_db)
    treble = change_db[freq_hz >= 6000] - change_db[(freq_hz >= 500) & (freq_hz <= 1500)].mean()
    assert np.abs(treble).max() < 1.5


def test_phone_result_leaves_a_broad_treble_step_to_the_microphone() -> None:
    """A broad treble step a phone reads stays in a phone result, ignoring the mic limits cuts it."""
    mag = biquad_db("high_shelf", 1600, 3.5, 0.7, FREQ_HZ, FS) - 30.0
    spots = {i: StepResult({}, [], _spot(mag)) for i in range(3)}
    engine = RoomCorrectionEngine()
    room = engine.compute_result(spots, None, "seat")
    freq_hz = np.array(room.data.freq_hz)

    def treble_change_db(options: DesignOptions) -> float:
        design = engine.design_versions(room.state, [DETAILED], TargetCurve(), options)[DETAILED]
        change = design.after_db["A"] - np.array(room.data.channels["A"].before_db)
        mids = change[(freq_hz >= 300) & (freq_hz <= 1000)].mean()
        return float(change[(freq_hz >= 2500) & (freq_hz <= 4000)].mean() - mids)

    assert abs(treble_change_db(DesignOptions())) < 0.5
    assert treble_change_db(DesignOptions(ignore_mic_limits=True)) < -2


def test_calibration_takes_the_microphone_out_of_the_room_response() -> None:
    """A treble rise the calibration file gives for the microphone is not read as the room's."""
    calibration = [(20.0, 0.0), (1000.0, 0.0), (10000.0, 6.0), (20000.0, 8.0)]
    mic_db = np.interp(np.log2(FREQ_HZ), np.log2([20.0, 1000.0, 10000.0, 20000.0]), [0, 0, 6, 8])
    spots = {i: StepResult({}, [], _spot(mic_db - 30.0)) for i in range(3)}

    room = RoomCorrectionEngine().compute_result(spots, "desktop", "seat", calibration=calibration)

    assert np.array(room.data.channels["A"].before_db) == pytest.approx(-30.0, abs=0.05)


def test_calibrated_microphone_corrects_up_to_16_khz() -> None:
    """With a calibration the correction reaches a treble peak a phone measurement leaves alone."""
    mag = biquad_db("peak", 13000, 8, 2, FREQ_HZ, FS) - 30.0
    spots = {i: StepResult({}, [], _spot(mag)) for i in range(3)}
    engine = RoomCorrectionEngine()

    flat = [(20.0, 0.0), (20000.0, 0.0)]
    calibrated = engine.compute_result(spots, "desktop", "seat", calibration=flat)
    phone = engine.compute_result(spots, "desktop", "seat")

    for variant in (PARAMETRIC, DETAILED):
        assert _cut_db(calibrated, calibrated.designs[variant], 12000, 14000) < -2.5
        assert _cut_db(phone, phone.designs[variant], 12000, 14000) > -0.5


def test_stored_calibrated_room_keeps_its_microphone_when_edited() -> None:
    """A calibrated profile reloaded for editing still follows the speaker and reaches 16 kHz."""
    mag = biquad_db("peak", 13000, 8, 2, FREQ_HZ, FS) - 30.0
    spots = {i: StepResult({}, [], _spot(mag)) for i in range(3)}
    engine = RoomCorrectionEngine()
    room = engine.compute_result(
        spots, "desktop", "seat", calibration=[(20.0, 0.0), (20000.0, 0.0)]
    )
    stored = json.loads(json.dumps(engine.dump_room(room.state, DesignOptions())))

    loaded = engine.load_room(stored)

    assert engine.follows_speaker(loaded, DesignOptions())
    designs = engine.design_versions(loaded, [PARAMETRIC, DETAILED], TargetCurve(), DesignOptions())
    for variant in (PARAMETRIC, DETAILED):
        assert _cut_db(room, designs[variant], 12000, 14000) < -2.5


def test_ignoring_mic_limits_corrects_a_12_khz_peak_from_a_phone() -> None:
    """With the mic limits ignored a phone measurement corrects a treble peak it otherwise leaves."""
    mag = biquad_db("peak", 12000, 8, 2, FREQ_HZ, FS) - 30.0
    spots = {i: StepResult({}, [], _spot(mag)) for i in range(3)}
    engine = RoomCorrectionEngine()
    phone = engine.compute_result(spots, "ios", "seat")
    options = DesignOptions(ignore_mic_limits=True)

    unlimited = engine.design_versions(phone.state, [DETAILED], TargetCurve(), options)[DETAILED]

    assert _cut_db(phone, unlimited, 11000, 13000) < -2.5
    assert _cut_db(phone, phone.designs[DETAILED], 11000, 13000) > -0.5


def _cut_db(room: EngineResult, design: VersionDesign, low_hz: float, high_hz: float) -> float:
    """Return the deepest cut of a design of channel A between two frequencies, against 1 kHz."""
    change = design.after_db["A"] - np.array(room.data.channels["A"].before_db)
    freq_hz = np.array(room.data.freq_hz)
    mid = change[(freq_hz >= 500) & (freq_hz <= 1500)].mean()
    return float(change[(freq_hz >= low_hz) & (freq_hz <= high_hz)].min() - mid)


@pytest.mark.parametrize("ignore_mic_limits", [False, True])
def test_neutral_follows_the_speaker_only_with_a_trusted_mic(ignore_mic_limits: bool) -> None:
    """A phone's own tilt reads as the speaker's slope, so a phone room's Neutral is Reference."""
    engine = RoomCorrectionEngine()
    state = engine._result(_sloped_room({"A": -1.2}), "native", []).state
    options = DesignOptions(ignore_mic_limits=ignore_mic_limits)

    neutral, reference = (
        engine.design_versions(state, [DETAILED], sound_target(preset), options)[DETAILED].after_db[
            "A"
        ]
        for preset in ("neutral", "reference")
    )

    assert engine.follows_speaker(state, options) is ignore_mic_limits
    assert np.array_equal(neutral, reference) is not ignore_mic_limits


@pytest.mark.parametrize(("preset", "tilt_db"), [("warm", 3.2), ("bright", -3.2)])
def test_phone_room_tilts_warm_and_bright_on_top_of_neutral(preset: str, tilt_db: float) -> None:
    """On a phone's mic Warm and Bright play about 3 dB more or less bass than treble than Neutral."""
    engine = RoomCorrectionEngine()
    result = engine._result(_sloped_room({"A": -1.2}), "native", [])
    freqs = np.array(result.data.freq_hz)

    neutral, tilted = (
        engine.design_versions(result.state, [DETAILED], sound_target(p), DesignOptions())[
            DETAILED
        ].after_db["A"]
        for p in ("neutral", preset)
    )

    change = tilted - neutral
    bass = change[(freqs >= 40) & (freqs <= 60)].mean()
    treble = change[(freqs >= 8000) & (freqs <= 12000)].mean()
    assert bass - treble == pytest.approx(tilt_db, abs=0.5)


def test_design_option_that_changes_the_correction_gets_its_own_allpass() -> None:
    """Bass timing designed with such an option off designs its own all-pass, not the default's."""
    engine = RoomCorrectionEngine()
    state = engine._result(_stereo_room(), "native", []).state
    designed = len(state.allpasses)

    engine.design_versions(
        state, [BASS_TIMING], TargetCurve(), DesignOptions(respect_speaker_bass=False)
    )

    assert len(state.allpasses) == designed + 1


def test_timing_is_keyed_by_speaker_and_version_name() -> None:
    """The timing of a result encodes as JSON under the names of its speakers and versions."""
    data = RoomCorrectionEngine()._result(_stereo_room(), "native", []).data

    encoded = json_loads(json_dumps(data.to_dict()))

    assert {name: set(timing["after_ms"]) for name, timing in encoded["timing"].items()} == {
        name: {"bass_timing", "full_timing"} for name in ("A", "B")
    }


def _stereo_result(mode: str, fl_gain_db: float = 2.0, fr_delay_s: float = 0.0) -> Any:
    """Return the engine result of 3 alike spots where FL plays `fl_gain_db` louder than FR."""
    shape = biquad_db("peak", 1000, 4, 2, FREQ_HZ, FS) - 30.0
    snr = np.full(len(FREQ_HZ), 40.0)
    channels = {
        name: ChannelResult(np.zeros(10), 0, FREQ_HZ, shape + gain, snr, delay_s, 0.0)
        for name, gain, delay_s in (("FL", fl_gain_db, 0.0), ("FR", 0.0, fr_delay_s))
    }
    spot = SpotResult(channels, FS, 0.0, [], False, PilotGate())
    spots = {index: StepResult({}, [], spot) for index in range(3)}
    return RoomCorrectionEngine().compute_result(spots, None, mode)


def _mid_level_db(result: Any, channel: str, variant: str) -> float:
    """Return the mean corrected level of a channel from 300 Hz to 3 kHz."""
    freqs = np.array(result.data.freq_hz)
    after = result.designs[variant].after_db[channel]
    return float(np.mean(after[(freqs >= 300) & (freqs <= 3000)]))


def test_seat_result_cuts_the_louder_speaker_to_center_the_pair() -> None:
    """At the seat, the level versions bring the louder speaker down to the other's level, never up."""
    seat = _stereo_result("seat")
    room = _stereo_result("room")

    for variant in (PARAMETRIC, DETAILED):
        assert _mid_level_db(seat, "FL", variant) == pytest.approx(
            _mid_level_db(seat, "FR", variant), abs=0.1
        )
        assert _mid_level_db(seat, "FR", variant) == pytest.approx(
            _mid_level_db(room, "FR", variant), abs=0.02
        )
    centering = seat.data.centering
    assert centering is not None
    assert (centering.level_db, centering.delay_ms, centering.delay_applied) == (
        pytest.approx(-2.0, abs=0.02),
        0.0,
        False,
    )


def test_room_result_leaves_the_level_of_each_speaker() -> None:
    """A whole room has no one seat to center on, so each speaker keeps its own level."""
    room = _stereo_result("room")

    for variant in (PARAMETRIC, DETAILED):
        assert _mid_level_db(room, "FL", variant) - _mid_level_db(
            room, "FR", variant
        ) == pytest.approx(2.0, abs=0.1)


OWN_BASS_HZ = (60.0, 120.0)


def _bass_result(*, level_dependent: bool = False, limiter_on: str | None = None) -> EngineResult:
    """
    Return the result of 3 alike stereo spots with a 70 Hz mode and a dip at 115 Hz.

    :param level_dependent: The seat's quieter sweep changed the shape from 60 to 120 Hz.
    :param limiter_on: The speaker whose own sweeps ducked the pilots.
    """
    mag = biquad_db("peak", 70, 10, 6, FREQ_HZ, FS) + biquad_db("peak", 115, -8, 3, FREQ_HZ, FS)
    in_band = (OWN_BASS_HZ[0] <= FREQ_HZ) & (OWN_BASS_HZ[1] >= FREQ_HZ)
    gate = PilotGate(
        speaker_limiter=limiter_on is not None,
        duck_db={ch: 3.0 if ch == limiter_on else 0.0 for ch in ("FL", "FR")},
    )

    def spot(seat: bool) -> SpotResult:
        linearity = np.where(in_band, 0.45, 1.0) if level_dependent and seat else None
        channels = {
            ch: ChannelResult(
                np.zeros(10),
                0,
                FREQ_HZ,
                mag - 30.0,
                np.full(len(FREQ_HZ), 40.0),
                0.0,
                0.0,
                linearity=linearity,
            )
            for ch in ("FL", "FR")
        }
        return SpotResult(channels, FS, 0.0, [], False, gate)

    spots = {index: StepResult({}, [], spot(index == 0)) for index in range(3)}
    return RoomCorrectionEngine().compute_result(spots, None, "seat")


def _change_db(result: EngineResult, variant: RoomCorrectionVariant, channel: str) -> np.ndarray:
    """Return how a version changes a channel, against its change from 300 Hz to 1 kHz."""
    freq_hz = np.array(result.data.freq_hz)
    change = result.designs[variant].after_db[channel] - np.array(
        result.data.channels[channel].before_db
    )
    return np.asarray(change - change[(freq_hz >= 300) & (freq_hz <= 1000)].mean())


def test_no_bass_boost_where_the_quieter_sweep_changed_the_bass() -> None:
    """No version fills a dip where the speaker changes its own bass with level, a mode is still cut."""
    plain = _bass_result()
    flagged = _bass_result(level_dependent=True)
    freq_hz = np.array(flagged.data.freq_hz)
    band = (freq_hz >= OWN_BASS_HZ[0]) & (freq_hz <= OWN_BASS_HZ[1])
    mode = int(np.argmin(np.abs(freq_hz - 70)))

    for variant in (PARAMETRIC, DETAILED):
        assert _change_db(plain, variant, "FL")[band].max() > 2.0
        change = _change_db(flagged, variant, "FL")
        assert change[band].max() <= 0.1
        assert change[mode] < -1.0


def test_no_bass_boost_only_on_the_speaker_whose_limiter_ducked() -> None:
    """A limiter seen on FR keeps every bass boost off FR and leaves the bands of FL as they were."""
    plain = _bass_result()
    limited = _bass_result(limiter_on="FR")

    assert not [
        b
        for b in limited.designs[PARAMETRIC].peq_bands
        if b.channel == "FR" and b.frequency < 300 and b.gain > 0
    ]
    assert [b for b in limited.designs[PARAMETRIC].peq_bands if b.channel == "FL"] == [
        b for b in plain.designs[PARAMETRIC].peq_bands if b.channel == "FL"
    ]


@pytest.mark.parametrize("level_dependent", [False, True])
def test_result_tells_that_a_speaker_processes_its_own_bass(level_dependent: bool) -> None:
    """A speaker that changes its bass with level is told with the result, any other is not."""
    result = _bass_result(level_dependent=level_dependent)

    assert result.data.speaker_bass is level_dependent


def test_stored_room_keeps_the_own_bass_mark() -> None:
    """room.json keeps where the speaker processes its bass."""
    engine = RoomCorrectionEngine()
    state = _bass_result(level_dependent=True).state
    stored = json.loads(json.dumps(engine.dump_room(state, DesignOptions())))

    loaded = engine.load_room(stored)

    np.testing.assert_array_equal(
        loaded.room.channels["FL"].own_bass, state.room.channels["FL"].own_bass
    )
