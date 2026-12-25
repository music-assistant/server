"""What room correction stores on disk and no client sees."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mashumaro import DataClassDictMixin, field_options
from music_assistant_models.dsp import (  # noqa: TC002 - mashumaro resolves field types at runtime
    ParametricEQBand,
)
from music_assistant_models.room_correction import (
    RoomCorrectionCalibration,
    RoomCorrectionCentering,
    RoomCorrectionChannelTiming,
    RoomCorrectionEarlySound,
    RoomCorrectionMode,
    RoomCorrectionReflection,
    RoomCorrectionRingingMode,
    RoomCorrectionSound,
    RoomCorrectionVariant,
)

from .constants import (
    PROFILE_FORMAT_VERSION,
    ROOM_FORMAT_VERSION,
    VIRTUAL_BASS_CUTOFF_HZ,
    VIRTUAL_BASS_OPTION,
)


def _cutoff(value: Any) -> float | None:
    """Return a stored virtual bass cutoff, None for one no profile is saved with."""
    low, high = VIRTUAL_BASS_CUTOFF_HZ
    if isinstance(value, int | float) and low <= value <= high:
        return float(value)
    return None


@dataclass(kw_only=True)
class ProfileCorrection(DataClassDictMixin):
    """The format of the taps in a profile's `correction.wav`."""

    sample_rate: int
    channels: int
    delay_samples: int
    # counts the changes of the taps, which each get a new file
    revision: int = 0


@dataclass(kw_only=True)
class ProfilePeq(DataClassDictMixin):
    """The bands of a parametric profile, which its taps hold as well."""

    bands: list[ParametricEQBand]
    preamp_db: float
    # the cut of each speaker on top of the preamp
    channel_gain_db: dict[str, float] = field(default_factory=dict)


@dataclass(kw_only=True)
class ProfileDetails(DataClassDictMixin):
    """What a profile plays and the measurement it was saved from."""

    session_id: str
    # the player volume the test signals played at
    test_volume: int | None = None
    variant: RoomCorrectionVariant = RoomCorrectionVariant.PARAMETRIC
    sound: RoomCorrectionSound = field(default_factory=RoomCorrectionSound)
    options: dict[str, bool] = field(default_factory=dict)
    # the gain the profile plays with
    level_match_db: float
    peq: ProfilePeq | None = None
    correction: ProfileCorrection
    # the cutoff in Hz the profile plays virtual bass with, None when it plays none
    virtual_bass_cutoff_hz: float | None = field(
        default=None, metadata=field_options(deserialize=_cutoff)
    )

    @property
    def playing_options(self) -> dict[str, bool]:
        """Return the design options, with virtual bass on only when the profile plays it."""
        return {**self.options, VIRTUAL_BASS_OPTION: self.virtual_bass_cutoff_hz is not None}


@dataclass(kw_only=True)
class StoredProfile(ProfileDetails):
    """A profile as its `profile.json` holds it."""

    profile_id: str
    name: str
    player_id: str
    # epoch seconds
    created_at: float
    format_version: int = PROFILE_FORMAT_VERSION


@dataclass(kw_only=True)
class ResultChannel(DataClassDictMixin):
    """A speaker of a result as the spots measured it."""

    # on the result's frequencies
    before_db: list[float]


@dataclass(kw_only=True)
class ResultData(DataClassDictMixin):
    """What a result shows that no design changes."""

    freq_hz: list[float]
    # by the speakers the session measured
    channels: dict[str, ResultChannel]
    # how many spots were combined
    spots: int
    phase_usable: bool
    # by speaker name
    timing: dict[str, RoomCorrectionChannelTiming] | None
    ringing: list[RoomCorrectionRingingMode]
    # the stereo pair can cancel modes
    pair_cancel: bool
    centering: RoomCorrectionCentering | None
    reflections: list[RoomCorrectionReflection]
    speaker_bass: bool
    # by speaker name
    early_sound: dict[str, RoomCorrectionEarlySound]


@dataclass(kw_only=True)
class StoredRoom(DataClassDictMixin):
    """A profile's `room.json`, which the profile can be designed again from."""

    format_version: int = ROOM_FORMAT_VERSION
    mode: RoomCorrectionMode
    channels: list[str]
    result: ResultData
    # K-weighted, a saved version plays at it
    loudness_reference_db: float
    # the engine's room state, which only the engine reads
    engine: dict[str, Any]


@dataclass(kw_only=True)
class StoredCalibration(DataClassDictMixin):
    """A stored microphone calibration file."""

    calibration_id: str
    name: str
    added_at: float
    # (frequency in Hz, dB) points
    curve: list[tuple[float, float]]

    def to_model(self) -> RoomCorrectionCalibration:
        """Return the calibration as the API sends it, without its curve."""
        return RoomCorrectionCalibration(calibration_id=self.calibration_id, name=self.name)
