"""Tests for the target and the desired correction."""

from __future__ import annotations

import numpy as np
import pytest
import scipy.signal as sig

from music_assistant.helpers.dsp import biquad_coefficients
from music_assistant.helpers.room_correction.fir import design_fir
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    RoomChannel,
    RoomResult,
)
from music_assistant.helpers.room_correction.peq import (
    fit_peq,
)
from music_assistant.helpers.room_correction.target import (
    DIP_LIFT_BOOST_DB,
    LOW_BOOST_DB,
    BiquadKind,
    Correction,
    TargetCurve,
    bass_limit_hz,
    biquad_db,
    desired_corrections,
    sound_target,
    stereo_centering,
)

from .common import FS


@pytest.mark.parametrize(("strong_correction", "cut_db"), [(False, -3.0), (True, -8.0)])
def test_a_peak_above_the_bass_is_cut_only_to_the_limit(
    strong_correction: bool, cut_db: float
) -> None:
    """A 15 dB peak at 2 kHz is cut by 3 dB, and by 8 dB with strong correction."""
    peak = 15 * np.exp(-0.5 * (np.log2(FREQ_HZ / 2000) / 0.5) ** 2)
    channel = RoomChannel(peak, np.ones(len(FREQ_HZ)), 0.0, 0.0)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])

    correction = desired_corrections(
        room, sound_target("reference"), 8000.0, strong_correction=strong_correction
    )["A"]

    assert correction.desired_db.min() == pytest.approx(cut_db)


def test_design_refuses_a_response_that_holds_no_number() -> None:
    """A room with a value that is no number gets a clear error, never bands or taps of NaN."""
    mag_db = np.zeros(len(FREQ_HZ))
    mag_db[100] = np.nan
    channel = RoomChannel(mag_db, np.ones(len(FREQ_HZ)), 0.0, 0.0)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])

    with pytest.raises(ValueError, match="channel A holds no number"):
        fit_peq(room, TargetCurve(), modes={})
    with pytest.raises(ValueError, match="channel A holds no number"):
        design_fir(room, "detailed", TargetCurve(), modes={})


def _correction(
    mag_db: np.ndarray, confidence: np.ndarray, target: TargetCurve, *, dip_lift: bool = False
) -> Correction:
    """Return the desired correction of a one channel room measured at 3 spots."""
    room = RoomResult(FREQ_HZ, {"A": RoomChannel(mag_db, confidence, 0.0, 0.0)}, [0, 1, 2], [])
    return desired_corrections(room, target, 8000.0, dip_lift=dip_lift)["A"]


@pytest.mark.parametrize("roll_off_hz", [60.0, 300.0, 1000.0, 2500.0])
def test_low_limit_follows_the_speakers_roll_off(roll_off_hz: float) -> None:
    """The corrected range starts where the speaker is 6 dB down, also far above the bass."""
    roll_off = np.clip(np.log2(FREQ_HZ / roll_off_hz) * 24, -30, 0)

    correction = _correction(roll_off, np.ones(len(FREQ_HZ)), TargetCurve())

    assert correction.low_limit_found
    assert correction.corrected_range_hz[0] == pytest.approx(roll_off_hz * 2**-0.25, rel=0.08)


@pytest.mark.parametrize("range_hi_hz", [8000.0, 16000.0, 20000.0])
@pytest.mark.parametrize("roll_off_hz", [60.0, 150.0, 500.0])
def test_treble_a_phone_reads_too_loud_is_not_taken_for_the_low_limit(
    roll_off_hz: float, range_hi_hz: float
) -> None:
    """A phone that reads the treble 18 dB too loud leaves the limit at the speaker's roll-off."""
    treble = np.interp(np.log2(FREQ_HZ), np.log2([4000, 8000]), [0, 18])
    roll_off = np.clip(np.log2(FREQ_HZ / roll_off_hz) * 24, -40, 0)
    channel = RoomChannel(roll_off + treble, np.ones(len(FREQ_HZ)), 0.0, 0.0)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0], [])

    correction = desired_corrections(room, TargetCurve(), range_hi_hz)["A"]

    assert correction.low_limit_found
    assert correction.corrected_range_hz[0] == pytest.approx(roll_off_hz * 2**-0.25, rel=0.08)


def test_a_speaker_without_treble_that_is_down_at_1_khz_is_not_read_as_playing_bass() -> None:
    """A roll-off found below 2 kHz counts even when the whole range does not show it."""
    mag_db = np.select([FREQ_HZ < 1200, FREQ_HZ < 2000], [-10.0, 0.0], -14.0)

    correction = _correction(mag_db, np.ones(len(FREQ_HZ)), TargetCurve())

    assert correction.low_limit_found
    assert correction.corrected_range_hz[0] >= 1000.0


def test_a_response_without_a_roll_off_says_that_no_low_limit_was_found() -> None:
    """A speaker that plays down to the lowest frequency is corrected from 25 Hz, and says so."""
    correction = _correction(np.zeros(len(FREQ_HZ)), np.ones(len(FREQ_HZ)), TargetCurve())

    assert not correction.low_limit_found
    assert correction.corrected_range_hz[0] == 25.0


def _speakers(*roll_offs_hz: float | None) -> RoomResult:
    """Return a room of speakers that roll off below these frequencies, None for no roll-off."""
    return RoomResult(
        FREQ_HZ,
        {
            f"speaker {index}": RoomChannel(
                np.zeros(len(FREQ_HZ))
                if roll_off is None
                else np.clip(np.log2(FREQ_HZ / roll_off) * 24, -30, 0),
                np.ones(len(FREQ_HZ)),
                0.0,
                0.0,
            )
            for index, roll_off in enumerate(roll_offs_hz)
        },
        [0],
        [],
    )


@pytest.mark.parametrize(
    ("roll_offs_hz", "limit_hz"),
    [((60.0,), 50.0), ((150.0,), 126.0), ((600.0, 600.0), 505.0), ((150.0, 60.0), 50.0)],
)
def test_bass_limit_is_that_of_the_deepest_speaker(
    roll_offs_hz: tuple[float, ...], limit_hz: float
) -> None:
    """The bass ends where the speaker that plays deepest is 6 dB down."""
    assert bass_limit_hz(_speakers(*roll_offs_hz)) == pytest.approx(limit_hz, rel=0.08)


def test_a_speaker_without_a_roll_off_plays_down_to_the_lowest_frequency() -> None:
    """One speaker of a pair whose bass has no end keeps the limit of the pair at the bottom."""
    assert bass_limit_hz(_speakers(150.0, None)) == 25.0


def test_bass_limit_ignores_the_treble_a_phone_reads_too_loud() -> None:
    """A phone that lifts 8 kHz by 18 dB does not make a bookshelf speaker look like a tiny one."""
    room = _speakers(60.0)
    lift_db = [0, 2.3, 2.3, 4.5, 9, 18.5]
    lift = np.interp(np.log2(FREQ_HZ), np.log2([1600, 2000, 4000, 5000, 6300, 8000]), lift_db)
    for channel in room.channels.values():
        channel.mag_db = channel.mag_db + lift

    assert bass_limit_hz(room) == pytest.approx(50.0, rel=0.08)


@pytest.mark.parametrize(
    ("q", "confidence", "lifted"),
    [(2.0, 1.0, True), (10.0, 1.0, False), (2.0, 0.6, False)],
)
def test_dip_lift_fills_only_broad_dips_every_spot_agrees_on(
    q: float, confidence: float, lifted: bool
) -> None:
    """A broad, trusted 12 dB dip is lifted by up to 6 dB, a narrow or unsure one stays at 3 dB."""
    mag = biquad_db("peak", 160, -12, q, FREQ_HZ, FS)
    trust = np.full(len(FREQ_HZ), confidence)
    at = int(np.argmin(np.abs(FREQ_HZ - 160)))

    plain = _correction(mag, trust, TargetCurve())
    lift = _correction(mag, trust, TargetCurve(), dip_lift=True)

    assert plain.desired_db[at] <= LOW_BOOST_DB * confidence + 1e-9
    expected = DIP_LIFT_BOOST_DB if lifted else plain.desired_db[at]
    assert lift.desired_db[at] == pytest.approx(expected)


def test_dip_lift_keeps_the_normal_boost_limit_outside_lifted_dips() -> None:
    """The parametric version lifts the broad trusted dip past the limit, but a narrow dip nearby stays at the limit."""
    mag = biquad_db("peak", 200, -12, 2.0, FREQ_HZ, FS) + biquad_db(
        "peak", 90, -12, 6.0, FREQ_HZ, FS
    )
    channel = RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])

    design = fit_peq(
        room,
        sound_target("reference"),
        dip_lift=True,
        modes={},
        offset_modes={},
        favor_peaks=False,
    )

    boost = np.sum(
        [biquad_db("peak", b.frequency, b.gain, b.q, FREQ_HZ, FS) for b in design.bands], axis=0
    )
    narrow = (FREQ_HZ > 60) & (FREQ_HZ < 135)
    broad = (FREQ_HZ > 170) & (FREQ_HZ < 240)
    assert boost[narrow].max() <= LOW_BOOST_DB + 0.05
    assert boost[broad].max() > LOW_BOOST_DB + 1.0


@pytest.mark.parametrize("variant", ["parametric", "detailed"])
@pytest.mark.parametrize(("bass_db", "treble_db"), [(6.0, 0.0), (0.0, 15.0)])
def test_bass_and_treble_change_the_correction_by_their_shelf_alone(
    variant: str, bass_db: float, treble_db: float
) -> None:
    """Bass and treble reach past the limits and the corrected range, and leave the mids as they are."""
    room = _sloped_room({"A": -1.2})

    def corrected(target: TargetCurve) -> np.ndarray:
        if variant == "parametric":
            return fit_peq(room, target, modes={}).predicted_db["A"]
        return design_fir(room, "detailed", target, modes={}).predicted_db["A"]

    stop_hz = desired_corrections(room, sound_target("neutral"), 8000.0)["A"].corrected_range_hz[0]
    shelf = (
        biquad_db("low_shelf", 100.0, bass_db, 0.7, FREQ_HZ, FS)
        + biquad_db("low_shelf", stop_hz, -bass_db, 1.0, FREQ_HZ, FS)
        + biquad_db("high_shelf", 8000.0, treble_db, 0.7, FREQ_HZ, FS)
    )
    change = corrected(sound_target("neutral", bass_db, treble_db)) - corrected(
        sound_target("neutral")
    )
    assert change == pytest.approx(shelf, abs=0.05)


@pytest.mark.parametrize("variant", ["parametric", "detailed"])
def test_bass_boost_stops_at_the_speakers_low_limit(variant: str) -> None:
    """A speaker that rolls off below 60 Hz gets the bass boost above its low limit only."""
    mag = np.minimum(0.0, 24 * np.log2(FREQ_HZ / 60))
    room = RoomResult(FREQ_HZ, {"A": RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0)}, [0], [])
    f_lo = desired_corrections(room, sound_target("neutral"), 8000.0)["A"].corrected_range_hz[0]

    def corrected(target: TargetCurve) -> np.ndarray:
        if variant == "parametric":
            return fit_peq(room, target, modes={}).predicted_db["A"]
        return design_fir(room, "detailed", target, modes={}).predicted_db["A"]

    change = corrected(sound_target("neutral", 6.0, 0.0)) - corrected(sound_target("neutral"))
    assert change[f_lo / 2**0.5 >= FREQ_HZ].max() < 0.5
    assert np.interp(2 * f_lo, FREQ_HZ, change) > 3.0


def test_bass_boost_leaves_a_speaker_without_bass_alone() -> None:
    """A speaker whose low limit lies far above the bass shelf gets no cut from a bass boost."""
    mag = np.minimum(0.0, 24 * np.log2(FREQ_HZ / 300))
    room = RoomResult(FREQ_HZ, {"A": RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0)}, [0], [])

    change = (
        fit_peq(room, sound_target("neutral", 6.0, 0.0), modes={}).predicted_db["A"]
        - fit_peq(room, sound_target("neutral"), modes={}).predicted_db["A"]
    )

    assert change == pytest.approx(0.0, abs=0.01)


@pytest.mark.parametrize("variant", ["parametric", "detailed"])
def test_headroom_covers_the_treble_boost_above_the_measured_range(variant: str) -> None:
    """A treble boost reaches its full gain above 20 kHz, where the correction cuts nothing."""
    mag = biquad_db("high_shelf", 12000, 6, 0.7, FREQ_HZ, FS)
    room = RoomResult(FREQ_HZ, {"A": RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0)}, [0], [])
    target = sound_target("neutral", 0.0, 6.0)
    n = 1 << 16
    f = np.fft.rfftfreq(n, 1 / FS).astype(np.float64)
    if variant == "parametric":
        design = fit_peq(room, target, range_hi_hz=20000.0, strong_correction=True, modes={})
        gain = design.preamp_db + np.sum(
            [biquad_db(b.type, b.frequency, b.gain, b.q, f, FS) for b in design.bands], axis=0
        )
    else:
        taps = design_fir(
            room, "detailed", target, range_hi_hz=20000.0, strong_correction=True, modes={}
        ).taps
        gain = 20 * np.log10(np.abs(np.fft.rfft(taps[:, 0], n)))
    assert gain.max() < 1e-3


def test_stereo_centering_cuts_the_louder_speaker() -> None:
    """The louder speaker of a pair is cut to the other, which keeps its level."""
    channels = {
        "FL": RoomChannel(np.zeros(len(FREQ_HZ)), np.ones(len(FREQ_HZ)), 0.0, 0.0),
        "FR": RoomChannel(np.full(len(FREQ_HZ), 3.0), np.ones(len(FREQ_HZ)), 0.002, 0.0),
    }
    room = RoomResult(FREQ_HZ, channels, [0, 1, 2], [])

    centering = stereo_centering(room, TargetCurve(), 8000.0)

    assert centering is not None
    assert centering.level_db == pytest.approx(3.0)
    assert centering.delay_s == pytest.approx(0.002)
    assert centering.gain_db == pytest.approx({"FL": 0.0, "FR": -3.0})


def test_tilt_on_top_raises_the_treble_by_its_slope() -> None:
    """A tilt of 1 dB per octave changes the correction by about 1 dB per octave."""
    room = RoomResult(
        FREQ_HZ,
        {"A": RoomChannel(np.zeros(len(FREQ_HZ)), np.ones(len(FREQ_HZ)), 0.0, 0.0)},
        [0],
        [],
    )

    def gain_db(tilt: float) -> np.ndarray:
        correction = desired_corrections(room, TargetCurve(tilt_on_top_db_per_octave=tilt), 8000.0)[
            "A"
        ]
        return np.asarray(correction.desired_db + correction.shelves_db(FREQ_HZ, FS))

    change = gain_db(1.0) - gain_db(0.0)
    slope = (np.interp(8000, FREQ_HZ, change) - np.interp(100, FREQ_HZ, change)) / np.log2(80)

    assert slope == pytest.approx(1.0, abs=0.25)


@pytest.mark.parametrize("gain_db", [4.0, -4.0])
def test_followed_treble_trend_leaves_broad_changes_and_corrects_narrow_ones(
    gain_db: float,
) -> None:
    """A treble shelf stays as measured, a narrow peak or dip on top of it is still corrected."""
    octaves = np.log2(FREQ_HZ / 2500)
    shelf = gain_db / (1 + np.exp(-4 * octaves))
    narrow = gain_db * np.exp(-0.5 * (np.log2(FREQ_HZ / 5000) / 0.1) ** 2)

    def desired_db(mag_db: np.ndarray, follow: bool) -> np.ndarray:
        room = RoomResult(
            FREQ_HZ, {"A": RoomChannel(mag_db, np.ones(len(FREQ_HZ)), 0.0, 0.0)}, [0, 1, 2], []
        )
        target = TargetCurve(
            tilt_db_per_octave=0.0, follow_offset_db_per_octave=None, follow_treble_trend=follow
        )
        return desired_corrections(room, target, 16000.0)["A"].desired_db

    treble = (FREQ_HZ >= 1500) & (FREQ_HZ <= 10000)
    at_5k = int(np.argmin(np.abs(FREQ_HZ - 5000)))

    assert np.abs(desired_db(shelf, follow=False)[treble]).max() > 1.5
    assert np.abs(desired_db(shelf, follow=True)[treble]).max() < 0.3
    assert desired_db(shelf + narrow, follow=True)[at_5k] * np.sign(gain_db) < -0.8


def _sloped_room(slopes: dict[str, float], spots: int = 3) -> RoomResult:
    """Return a room whose channels fall by a straight line in dB per octave, fully trusted."""
    channels = {
        ch: RoomChannel(slope * np.log2(FREQ_HZ / 1000), np.ones(len(FREQ_HZ)), 0.0, 0.0)
        for ch, slope in slopes.items()
    }
    return RoomResult(FREQ_HZ, channels, list(range(spots)), [])


def _corrected_slope(room: RoomResult, preset: str, channel: str) -> float:
    """Return the slope in dB per octave of a channel corrected to a preset, 500 Hz-2.5 kHz."""
    corr = desired_corrections(room, sound_target(preset), 8000.0)[channel]
    band = (FREQ_HZ >= 500) & (FREQ_HZ <= 2500)
    corrected = room.channels[channel].mag_db + corr.desired_db
    return float(np.polyfit(np.log2(FREQ_HZ[band]), corrected[band], 1)[0])


def test_neutral_keeps_the_speakers_own_slope_and_reference_the_fixed_tilt() -> None:
    """A speaker falling 1.2 dB per octave keeps its treble under Neutral, Reference lifts it."""
    room = _sloped_room({"A": -1.2})
    mids = (FREQ_HZ >= 400) & (FREQ_HZ <= 4000)
    at_4k = int(np.argmin(np.abs(FREQ_HZ - 4000)))

    neutral = desired_corrections(room, sound_target("neutral"), 8000.0)["A"].desired_db
    reference = desired_corrections(room, sound_target("reference"), 8000.0)["A"].desired_db

    assert np.abs(neutral[mids]).max() < 0.05
    assert reference[at_4k] > neutral[at_4k] + 1.0


@pytest.mark.parametrize(("speaker", "corrected"), [(-2.0, -1.5), (0.5, 0.0)])
def test_neutral_corrects_an_unlikely_slope_to_the_nearest_likely_one(
    speaker: float, corrected: float
) -> None:
    """A slope steeper than -1.5 or rising above 0 dB per octave is corrected to that limit."""
    assert _corrected_slope(_sloped_room({"A": speaker}), "neutral", "A") == pytest.approx(
        corrected, abs=0.02
    )


def test_neutral_leaves_the_shape_of_the_bass_target() -> None:
    """Below the transition the followed target differs from the fixed one by its level only."""
    room = _sloped_room({"A": -1.2})
    bass = (FREQ_HZ >= 30) & (FREQ_HZ < 300)

    neutral = desired_corrections(room, sound_target("neutral"), 8000.0)["A"].desired_db
    reference = desired_corrections(room, sound_target("reference"), 8000.0)["A"].desired_db

    assert np.ptp((neutral - reference)[bass]) < 0.01


def test_neutral_keeps_the_fixed_tilt_below_three_spots() -> None:
    """Two spots cannot tell the speaker's slope from the seat's, so Neutral is Reference there."""
    room = _sloped_room({"A": -1.2}, spots=2)

    neutral = desired_corrections(room, sound_target("neutral"), 8000.0)["A"].desired_db
    reference = desired_corrections(room, sound_target("reference"), 8000.0)["A"].desired_db

    np.testing.assert_array_equal(neutral, reference)


def test_neutral_gives_both_speakers_of_a_pair_one_slope() -> None:
    """Left and right are corrected to the slope they share, so the image does not tilt."""
    room = _sloped_room({"FL": -1.0, "FR": -0.4})

    left, right = (_corrected_slope(room, "neutral", ch) for ch in ("FL", "FR"))

    assert left == pytest.approx(right, abs=0.01)
    assert left == pytest.approx(-0.7, abs=0.02)


def test_dip_lift_lifts_nothing_where_the_speaker_processes_its_own_bass() -> None:
    """A broad, trusted dip in bass the speaker processes itself stays unfilled with dip lift on."""
    mag = biquad_db("peak", 160, -12, 2.0, FREQ_HZ, FS)
    channel = RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0, own_bass=FREQ_HZ < 300)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])

    corr = desired_corrections(room, sound_target("reference"), 8000.0, dip_lift=True)["A"]

    assert corr.desired_db[FREQ_HZ < 300].max() <= 0.0


@pytest.mark.parametrize("kind", ["peak", "low_shelf", "high_shelf"])
def test_the_design_sees_a_band_as_the_dsp_chain_plays_it(kind: BiquadKind) -> None:
    """`biquad_db` follows the coefficients the DSP chain plays a band with."""
    b, den = biquad_coefficients(kind, 80.0, -9.0, 4.0, FS)
    _, response = sig.freqz(b, den, worN=FREQ_HZ, fs=FS)

    np.testing.assert_allclose(
        biquad_db(kind, 80.0, -9.0, 4.0, FREQ_HZ, FS), 20 * np.log10(np.abs(response)), atol=1e-6
    )
