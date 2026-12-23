"""Tests for the FIR versions of a correction."""

from __future__ import annotations

import numpy as np
import pytest
import scipy.signal as sig

from music_assistant.helpers.room_correction.fir import design_fir, design_firs
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    FIRVariant,
    RoomChannel,
    RoomResult,
)
from music_assistant.helpers.room_correction.modes import ModalBand
from music_assistant.helpers.room_correction.target import (
    TargetCurve,
    desired_corrections,
    sound_target,
)

from .common import FS
from .test_target import _sloped_room

ONSET_N = 480


def test_detailed_taps_play_the_predicted_correction() -> None:
    """The detailed taps change the level by what `predicted_db` says, up to one gain for the headroom."""
    room = _sloped_room({"A": -1.2})
    design = design_fir(room, "detailed", sound_target("neutral", 4.0, 0.0))

    _, response = sig.freqz(design.taps[:, 0].astype(np.float64), worN=FREQ_HZ, fs=FS)
    change = 20 * np.log10(np.abs(response))
    predicted = design.predicted_db["A"] - room.channels["A"].mag_db

    assert predicted.max() - predicted.min() > 3.0
    assert np.ptp(change - predicted) < 0.1


def _ringing_ir(reflection_n: int) -> np.ndarray:
    """Return a 0.5 s IR: 40 Hz 4th-order high-pass, one reflection and a 42 Hz room mode."""
    h = np.zeros(FS // 2)
    t = np.arange(len(h) - ONSET_N) / FS
    h[ONSET_N] = 1.0
    h[ONSET_N + reflection_n] = 0.3
    h[ONSET_N:] += 0.05 * np.exp(-t / 0.3) * np.sin(2 * np.pi * 42 * t)
    ir: np.ndarray = sig.lfilter(*sig.butter(4, 40, "highpass", fs=FS), h)
    return ir


@pytest.mark.parametrize(
    "modes",
    # beside the narrow cut of a ringing mode, the rest of the correction would lift the bass
    [[], [ModalBand(36.0, 20.0, -12.0, 0.6)]],
)
@pytest.mark.parametrize("variant", ["detailed", "bass_timing", "full_timing"])
def test_nothing_is_boosted_below_the_speakers_low_limit(
    variant: FIRVariant, modes: list[ModalBand]
) -> None:
    """The bass a speaker cannot play is never lifted, while the bass above it is filled."""
    roll_off = np.clip(np.log2(FREQ_HZ / 60) * 24, -30, 0)
    irs = [_ringing_ir(reflection_n) for reflection_n in (150, 230, 400)]
    channel = RoomChannel(roll_off, np.ones(len(FREQ_HZ)), 0.0, 0.0, irs, ONSET_N)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])
    f_lo = desired_corrections(room, TargetCurve(), 8000.0)["A"].corrected_range_hz[0]

    design = design_fir(room, variant, TargetCurve(), modes={"A": modes})

    _, response = sig.freqz(design.taps[:, 0].astype(np.float64), worN=FREQ_HZ, fs=FS)
    gain = 20 * np.log10(np.abs(response))
    # the taps carry the headroom for their largest gain
    gain -= np.interp(1000.0, FREQ_HZ, gain)
    # the taps are too short to end a boost at once, a sixth of an octave is enough
    assert gain[f_lo / 2 ** (1 / 6) >= FREQ_HZ].max() < 0.3
    assert np.interp(1.2 * f_lo, FREQ_HZ, gain) > 2.0


@pytest.mark.parametrize("own_bass", [False, True])
@pytest.mark.parametrize("variant", ["detailed", "bass_timing", "full_timing"])
def test_nothing_is_boosted_beside_cuts_in_bass_the_speaker_processes_itself(
    variant: FIRVariant, own_bass: bool
) -> None:
    """The bass between two narrow cuts is lifted only while the speaker does not process it itself."""
    irs = [_ringing_ir(reflection_n) for reflection_n in (150, 230, 400)]
    channel = RoomChannel(np.zeros(len(FREQ_HZ)), np.ones(len(FREQ_HZ)), 0.0, 0.0, irs, ONSET_N)
    if own_bass:
        channel.own_bass = FREQ_HZ < 200
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])
    flat = TargetCurve(low_shelf_db=0.0, tilt_db_per_octave=0.0, follow_offset_db_per_octave=None)
    modes = [ModalBand(60.0, 10.0, -12.0, 0.6), ModalBand(72.0, 10.0, -12.0, 0.6)]

    design = design_fir(room, variant, flat, modes={"A": modes})

    _, response = sig.freqz(design.taps[:, 0].astype(np.float64), worN=FREQ_HZ, fs=FS)
    gain = 20 * np.log10(np.abs(response))
    gain -= np.interp(1000.0, FREQ_HZ, gain)
    most = gain[(FREQ_HZ > 30) & (FREQ_HZ < 180)].max()
    assert most < 0.1 if own_bass else most > 0.8


def test_phase_variants_keep_level_magnitude() -> None:
    """The timing versions change only phase: their magnitude matches detailed within 0.05 dB at 1/6 octave."""
    irs = [_ringing_ir(reflection_n) for reflection_n in (150, 230, 400)]
    channel = RoomChannel(np.zeros(len(FREQ_HZ)), np.ones(len(FREQ_HZ)), 0.0, 0.0, irs, ONSET_N)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])
    level = design_fir(room, "detailed", TargetCurve())
    n = 1 << 17
    f = np.fft.rfftfreq(n, 1 / FS)
    band = (f > 30) & (f < 16000)
    edges = np.searchsorted(f, np.outer(f[band], 2 ** np.array([-1 / 12, 1 / 12])))

    for variant in ("bass_timing", "full_timing"):
        phase = design_fir(room, variant, TargetCurve())
        ratio = np.abs(np.fft.rfft(phase.taps[:, 0], n) / np.fft.rfft(level.taps[:, 0], n)) ** 2
        # each variant carries the headroom for its own peak
        ratio /= np.median(ratio[band])
        csum = np.concatenate([[0.0], np.cumsum(ratio)])
        smoothed = (csum[edges[:, 1] + 1] - csum[edges[:, 0]]) / (edges[:, 1] + 1 - edges[:, 0])
        assert np.max(np.abs(10 * np.log10(smoothed))) < 0.05
        assert phase.latency_s == pytest.approx(0.06)


def test_bass_variant_removes_most_of_the_bass_delay() -> None:
    """Bass timing brings the bass, late behind a high-pass and a ringing mode, closer to the treble."""
    irs = [_ringing_ir(reflection_n) for reflection_n in (150, 230, 400)]
    channel = RoomChannel(np.zeros(len(FREQ_HZ)), np.ones(len(FREQ_HZ)), 0.0, 0.0, irs, ONSET_N)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])

    before_s, after_s = design_fir(room, "bass_timing", TargetCurve()).bass_delay_s["A"]

    assert before_s > 0.01
    assert abs(after_s) < 0.5 * before_s


def _stereo_room(delay_b_s: float = 0.0) -> RoomResult:
    """Return a stereo room whose speakers roll off at different frequencies in the low bass."""
    channels = {}
    for name, corner_hz, reflections in (("A", 40, (150, 230, 400)), ("B", 55, (190, 310, 470))):
        irs = []
        for reflection_n in reflections:
            h = np.zeros(FS // 2)
            h[ONSET_N] = 1.0
            h[ONSET_N + reflection_n] = 0.3
            irs.append(sig.lfilter(*sig.butter(4, corner_hz, "highpass", fs=FS), h))
        delay = delay_b_s if name == "B" else 0.0
        mag = np.zeros(len(FREQ_HZ))
        channels[name] = RoomChannel(mag, np.ones(len(FREQ_HZ)), delay, 0.0, irs, ONSET_N)
    return RoomResult(FREQ_HZ, channels, [0, 1, 2], [])


@pytest.mark.parametrize("variant", ["detailed", "bass_timing"])
def test_channel_gain_changes_the_level_of_that_channel_only(variant: FIRVariant) -> None:
    """A gain given for one channel lowers it against the other channel, alike at every frequency."""
    room = _stereo_room()

    plain = design_firs(room, [variant], TargetCurve())[variant]
    lowered = design_firs(room, [variant], TargetCurve(), channel_gain_db={"B": -3.0})[variant]

    def b_over_a_db(taps: np.ndarray) -> np.ndarray:
        a, b = (
            np.abs(sig.freqz(taps[:, col].astype(np.float64), worN=FREQ_HZ, fs=FS)[1])
            for col in (0, 1)
        )
        ratio: np.ndarray = 20 * np.log10(b / a)
        return ratio

    # the headroom is one gain for both channels, so it leaves their ratio alone
    assert b_over_a_db(lowered.taps) - b_over_a_db(plain.taps) == pytest.approx(-3.0, abs=0.05)
    assert lowered.predicted_db["A"] == pytest.approx(plain.predicted_db["A"])
    assert lowered.predicted_db["B"] == pytest.approx(plain.predicted_db["B"] - 3.0)


def test_supplied_allpass_is_used_for_the_timing() -> None:
    """A timing version plays the all-pass it is given instead of one designed from the room."""
    room = _stereo_room()
    allpass = np.zeros(2400)
    allpass[2000] = 1.0

    designs = design_firs(
        room, ["detailed", "bass_timing"], TargetCurve(), allpasses={"bass_timing": allpass}
    )

    level, timed = designs["detailed"].taps, designs["bass_timing"].taps
    assert np.abs(timed[:2000]).max() < 1e-6
    assert timed[2000 : 2000 + len(level)] == pytest.approx(level, abs=1e-6)
    assert designs["bass_timing"].allpass is allpass
    assert designs["bass_timing"].bass_delay_s == {}


def test_phase_variants_keep_the_channels_in_phase() -> None:
    """The timing versions add the same phase to every channel, so sound both speakers play adds up as before."""
    room = _stereo_room()
    level = design_fir(room, "detailed", TargetCurve())
    n = 1 << 17
    f = np.fft.rfftfreq(n, 1 / FS)
    band = (f > 50) & (f < 8000)

    for variant in ("bass_timing", "full_timing"):
        taps = design_fir(room, variant, TargetCurve()).taps
        added = [
            np.fft.rfft(taps[:, col], n) / np.fft.rfft(level.taps[:, col], n) for col in (0, 1)
        ]
        between = np.degrees(np.abs(np.angle(added[0][band] / added[1][band])))
        assert np.max(between) < 5
