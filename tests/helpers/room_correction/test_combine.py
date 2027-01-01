"""Tests for combining analyzed spots into one room result."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

import numpy as np
import pytest

from music_assistant.helpers.room_correction.advice import speaker_bass_advice
from music_assistant.helpers.room_correction.analysis import (
    analyze_spot,
)
from music_assistant.helpers.room_correction.combine import (
    combine_spots,
    same_spot,
)
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    ChannelResult,
    Mode,
    PilotGate,
    Schedule,
    ScheduleSpec,
    SpotResult,
)
from music_assistant.helpers.room_correction.stimulus import build_schedule
from music_assistant.helpers.room_correction.target import TRANSITION_HZ

from .common import FS
from .test_analysis import _record_spot


@pytest.fixture(scope="module")
def schedule() -> Schedule:
    """Return a stereo schedule with pilot tones."""
    return build_schedule(ScheduleSpec(["A", "B"]))


def test_same_spot_tells_a_still_phone_from_a_small_move(schedule: Schedule) -> None:
    """Two spots with the phone left in place match, a move of about 1 cm does not."""
    seat = analyze_spot(_record_spot(schedule, 0, seed=1), FS, schedule)
    again = analyze_spot(_record_spot(schedule, 0, seed=2), FS, schedule)
    moved = analyze_spot(_record_spot(schedule, 1, seed=3), FS, schedule)

    assert same_spot(seat, again)
    assert not same_spot(seat, moved)


def _spot(shape_db: np.ndarray) -> SpotResult:
    channel = ChannelResult(
        np.zeros(10), 0, FREQ_HZ, shape_db, np.full(len(FREQ_HZ), 40.0), 0.0, 0.0
    )
    return SpotResult({"A": channel}, FS, 0.0, [], True, PilotGate())


def test_combine_drops_outlier_spot() -> None:
    """A spot whose response shape differs from the rest is left out of the average."""
    rng = np.random.default_rng(2)
    shapes = [rng.normal(0, 0.3, len(FREQ_HZ)) for _ in range(5)]
    shapes[3] += np.where((FREQ_HZ > 300) & (FREQ_HZ < 3000), 8.0, 0.0)

    room = combine_spots([_spot(s) for s in shapes])

    assert room.spots_dropped == [3]


@pytest.mark.parametrize("speakers", ["AB", "ABC"])
def test_spots_are_all_kept_with_less_confidence_when_under_two_agree(speakers: str) -> None:
    """Speakers that each rule out another spot leave a result, trusted less for the spread."""
    bump = np.where((FREQ_HZ > 300) & (FREQ_HZ < 3000), 12.0, 0.0)
    flat = np.zeros(len(FREQ_HZ))
    spots = []
    for index in range(3):
        channels = {
            ch: _spot(bump if index == k else flat).channels["A"] for k, ch in enumerate(speakers)
        }
        spots.append(replace(_spot(flat), channels=channels))

    room = combine_spots(spots)

    alike = combine_spots([_spot(flat)] * 3)
    assert room.spots_used == [0, 1, 2]
    assert room.spots_dropped == []
    assert room.channels["A"].confidence.mean() < 0.9 * alike.channels["A"].confidence.mean()


@pytest.mark.parametrize(("mode", "power"), [("seat", (2 * 2 + 3) / 5), ("room", (2 + 3) / 4)])
def test_seat_mode_counts_the_first_spot_double(mode: Mode, power: float) -> None:
    """The seat outweighs the other spots of a seat session, a room session averages them alike."""
    bass = FREQ_HZ < 200
    spots = [_spot(np.where(bass, 10 * np.log10(p), 0.0)) for p in (2.0, 1.0, 1.0, 1.0)]

    room = combine_spots(spots, mode=mode)

    assert room.channels["A"].mag_db[FREQ_HZ < 150] == pytest.approx(10 * np.log10(power))


def test_seat_mode_keeps_the_seat_where_it_is_the_highest_spot() -> None:
    """A peak only the seat has still counts double, also from 5 spots on."""
    bass = FREQ_HZ < 200
    powers = (4.0, 0.5, 1.0, 1.0, 1.5)
    spots = [_spot(np.where(bass, 10 * np.log10(p), 0.0)) for p in powers]

    room = combine_spots(spots)

    assert room.channels["A"].mag_db[FREQ_HZ < 150] == pytest.approx(10 * np.log10((2 * 4 + 2) / 4))


def test_spot_closer_to_the_speaker_counts_like_the_others() -> None:
    """A spot louder at every frequency weighs the same as a quieter one."""
    bass = FREQ_HZ < 200
    spots = [
        _spot(np.where(bass, 10 * np.log10(p), 0.0) + level)
        for p, level in ((2.0, 10.0), (1.0, 0.0), (1.0, 0.0), (1.0, 0.0))
    ]

    room = combine_spots(spots, mode="room")

    mag_db = room.channels["A"].mag_db
    assert mag_db[FREQ_HZ < 150] - mag_db[FREQ_HZ > 500].mean() == pytest.approx(
        10 * np.log10((2 + 3) / 4)
    )


def test_spot_noisy_only_in_the_treble_is_skipped_there_only() -> None:
    """A spot buried in noise above 4 kHz leaves the treble to the other spots, not untrusted."""
    spots = [_spot(np.zeros(len(FREQ_HZ))) for _ in range(3)]
    treble = FREQ_HZ > 4000
    noisy = spots[2].channels["A"]
    noisy.snr_db = np.where(treble, 3.0, 40.0)
    noisy.mag_db = np.where(treble, 6.0, 0.0)

    room = combine_spots(spots, mic="ignore_mic_limits")

    assert room.spots_used == [0, 1, 2]
    assert room.channels["A"].confidence[treble] == pytest.approx(1.0)
    assert room.channels["A"].mag_db[treble] == pytest.approx(0.0, abs=1e-6)


def test_combine_lowers_every_spot_where_the_seat_found_level_dependence() -> None:
    """The seat's linearity scales the confidence of the combined result."""
    rng = np.random.default_rng(3)
    spots = [_spot(rng.normal(0, 0.3, len(FREQ_HZ))) for _ in range(3)]
    linearity = np.where(FREQ_HZ < 200, 0.5, 1.0)
    spots[0].channels["A"].linearity = linearity

    plain = combine_spots(
        [replace(p, channels={"A": replace(p.channels["A"], linearity=None)}) for p in spots]
    )
    room = combine_spots(spots)

    assert room.channels["A"].confidence == pytest.approx(
        plain.channels["A"].confidence * linearity
    )


def test_active_speaker_limiter_gets_speaker_bass_advice() -> None:
    """A limiter in one speaker marks the whole bass of that speaker as its own processing."""
    gate = PilotGate(speaker_limiter=True, duck_db={"A": 4.0, "B": 0.2})
    spots = [_spot(np.zeros(len(FREQ_HZ))) for _ in range(3)]
    for spot in spots:
        spot.channels["B"] = replace(spot.channels["A"])
    assert speaker_bass_advice(combine_spots(spots)) == []

    room = combine_spots([replace(spots[0], pilot_gate=gate), *spots[1:]])

    assert speaker_bass_advice(room) == [{"code": "speaker_bass"}]
    own_bass = {ch: rc.own_bass for ch, rc in room.channels.items()}
    assert own_bass["A"] is not None
    assert own_bass["B"] is not None
    assert own_bass["A"].tolist() == (FREQ_HZ < TRANSITION_HZ).tolist()
    assert not own_bass["B"].any()


def test_bass_that_varies_with_volume_gets_speaker_bass_advice() -> None:
    """Bass that changed shape at the quieter sweep counts as processed by the speaker there."""
    spots = [_spot(np.zeros(len(FREQ_HZ))) for _ in range(3)]
    spots[0].channels["A"].linearity = np.ones(len(FREQ_HZ))
    assert speaker_bass_advice(combine_spots(spots)) == []

    spots[0].channels["A"].linearity = np.where(FREQ_HZ < 80, 0.0, 1.0)
    room = combine_spots(spots)

    assert speaker_bass_advice(room) == [{"code": "speaker_bass"}]
    own_bass = room.channels["A"].own_bass
    assert own_bass is not None
    assert own_bass[FREQ_HZ < 80].all()
    assert not own_bass[FREQ_HZ > 160].any()


@pytest.mark.parametrize("found_by", ["quieter sweep", "limiter"])
def test_bass_processing_found_only_at_an_outlier_spot_still_counts(found_by: str) -> None:
    """A seat left out of the average still tells that the speaker processes its own bass."""
    bump = np.where((FREQ_HZ > 300) & (FREQ_HZ < 3000), 8.0, 0.0)
    spots = [_spot(bump), *(_spot(np.zeros(len(FREQ_HZ))) for _ in range(3))]
    if found_by == "limiter":
        spots[0].pilot_gate = PilotGate(speaker_limiter=True, duck_db={"A": 4.0})
    else:
        spots[0].channels["A"].linearity = np.where(FREQ_HZ < 80, 0.0, 1.0)

    room = combine_spots(spots, mic="ignore_mic_limits")

    assert room.spots_dropped == [0]
    assert speaker_bass_advice(room) == [{"code": "speaker_bass"}]
    own_bass = room.channels["A"].own_bass
    assert own_bass is not None
    assert own_bass[FREQ_HZ < 80].all()
    if found_by == "quieter sweep":
        assert room.channels["A"].confidence[FREQ_HZ < 80].max() == 0.0


def test_phone_microphone_is_trusted_only_where_it_measures_well() -> None:
    """A phone's own microphone counts fully in the midrange, little at 20 Hz, not from 8 kHz."""
    spots = [_spot(np.zeros(len(FREQ_HZ))) for _ in range(3)]

    native = combine_spots(spots).channels["A"].confidence
    calibrated = combine_spots(spots, mic="calibrated").channels["A"].confidence

    assert native[np.argmin(np.abs(FREQ_HZ - 1000))] == 1.0
    assert native[0] == pytest.approx(0.3)
    assert native[FREQ_HZ >= 8000].max() == 0.0
    assert calibrated[np.argmin(np.abs(FREQ_HZ - 10000))] == 1.0


@pytest.mark.parametrize(("snr_db", "confidence"), [(10.0, 0.0), (17.5, 0.5), (25.0, 1.0)])
def test_confidence_follows_the_signal_to_noise_ratio(snr_db: float, confidence: float) -> None:
    """A response counts from 10 dB over the noise on, and fully from 25 dB."""
    spots = [_spot(np.zeros(len(FREQ_HZ))) for _ in range(3)]
    for spot in spots:
        spot.channels["A"].snr_db = np.full(len(FREQ_HZ), snr_db)

    room = combine_spots(spots, mic="ignore_mic_limits")

    assert room.channels["A"].confidence == pytest.approx(confidence)


@pytest.mark.parametrize(("spread_db", "confidence"), [(3.0, 1.0), (4.5, 0.5), (6.0, 0.0)])
def test_confidence_follows_how_far_the_spots_agree(spread_db: float, confidence: float) -> None:
    """Spots that differ by 3 dB at a frequency still count fully there, by 6 dB not at all."""
    bass, band = FREQ_HZ < 150, (FREQ_HZ > 50) & (FREQ_HZ < 90)
    spots = [_spot(np.where(bass, sign * spread_db, 0.0)) for sign in (1, -1, 1, -1)]

    room = combine_spots(spots, mic="ignore_mic_limits")

    assert room.spots_dropped == []
    assert room.channels["A"].confidence[band] == pytest.approx(confidence, abs=0.02)
    assert room.channels["A"].confidence[FREQ_HZ > 500] == pytest.approx(1.0)


def test_combine_refuses_an_unknown_mode() -> None:
    """A mode the engine does not know is named in the error, as a stored session may hold one."""
    with pytest.raises(ValueError, match="Unknown room correction mode 'car'"):
        combine_spots([_spot(np.zeros(len(FREQ_HZ)))], mode=cast("Any", "car"))


def test_room_without_usable_timing_says_so_in_its_own_field() -> None:
    """Spots that lost their timing leave a room whose level can be corrected, with no issue."""
    spots = [replace(_spot(np.zeros(len(FREQ_HZ))), phase_usable=False) for _ in range(3)]

    room = combine_spots(spots)

    assert not room.phase_usable
