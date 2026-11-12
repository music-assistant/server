"""What room correction stores on disk and no client sees."""

from __future__ import annotations

from dataclasses import dataclass, field

from mashumaro import DataClassDictMixin
from music_assistant_models.dsp import (
    ParametricEQBand,  # noqa: TC002 - mashumaro resolves field types at runtime
)
from music_assistant_models.room_correction import (
    RoomCorrectionOption,
    RoomCorrectionSound,
    RoomCorrectionVariant,
)

from .constants import PROFILE_FORMAT_VERSION


@dataclass(kw_only=True)
class ProfileCorrection(DataClassDictMixin):
    """The format of the taps in a profile's `correction.wav`."""

    sample_rate: int
    channels: int
    delay_samples: int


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
    options: dict[RoomCorrectionOption, bool] = field(default_factory=dict)
    # the gain the profile plays with
    level_match_db: float
    peq: ProfilePeq | None = None
    correction: ProfileCorrection


@dataclass(kw_only=True)
class StoredProfile(ProfileDetails):
    """A profile as its `profile.json` holds it."""

    profile_id: str
    name: str
    player_id: str
    # epoch seconds
    created_at: float
    format_version: int = PROFILE_FORMAT_VERSION
