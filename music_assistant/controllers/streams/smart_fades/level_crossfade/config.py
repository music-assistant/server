"""Configuration, built-in presets, and transition plan models for level-triggered crossfade."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any

from music_assistant.constants import CONF_PLAYER_QUEUES
from music_assistant.controllers.streams.constants import (
    CONF_LEVEL_CROSSFADE_FADE_IN_PCT,
    CONF_LEVEL_CROSSFADE_FADE_OUT_CURVE,
    CONF_LEVEL_CROSSFADE_MAX_OVERLAP,
    CONF_LEVEL_CROSSFADE_PRESET,
    CONF_LEVEL_CROSSFADE_TRIGGER_DB,
    DEFAULT_LEVEL_CROSSFADE_FADE_IN_PCT,
    DEFAULT_LEVEL_CROSSFADE_FADE_OUT_CURVE,
    DEFAULT_LEVEL_CROSSFADE_MAX_OVERLAP,
    DEFAULT_LEVEL_CROSSFADE_PRESET,
    DEFAULT_LEVEL_CROSSFADE_TRIGGER_DB,
    LEVEL_CROSSFADE_LOOKAHEAD,
    LEVEL_CROSSFADE_PRESET_CUSTOM,
)

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

# Default minimum overlap floor when overlapping is enabled (50 ms protects cold endings
# while still letting genuine fade-outs overlap cleanly).
DEFAULT_MIN_OVERLAP_SEC = 0.05

# Built-in listening presets selectable from Player Queues -> Crossfade settings.
# Named presets are resolved directly at playback time without rewriting saved config values;
# choosing "custom" reads the user's tuning sliders instead.
LEVEL_CROSSFADE_PRESETS: dict[str, dict[str, Any]] = {
    # Radio-style default: waits for a -25 dB drop, starts the next track immediately at full
    # volume (0% fade-in), and smoothly ducks the outgoing tail (1.7 curve, up to 8.5 s).
    "radio": {
        "auto_mix": True,
        "trigger_db": -25.0,
        "min_overlap_sec": DEFAULT_MIN_OVERLAP_SEC,
        "max_overlap_sec": 8.5,
        "fade_out_curve": 1.7,
        "fade_in_time_pct": 0.0,
        "min_track_duration_sec": 0.0,
    },
    # Tighter high-energy transitions: earlier -6 dB cue, longer overlap cap, steeper 2.0 duck.
    "club": {
        "auto_mix": True,
        "trigger_db": -6.0,
        "min_overlap_sec": 0.0,
        "max_overlap_sec": 12.0,
        "fade_out_curve": 2.0,
        "fade_in_time_pct": 0.0,
        "min_track_duration_sec": 30.0,
    },
    # Soft blend: gentler -18 dB cue with a 40% incoming fade-in ramp for relaxed listening.
    "gentle": {
        "auto_mix": True,
        "trigger_db": -18.0,
        "min_overlap_sec": DEFAULT_MIN_OVERLAP_SEC,
        "max_overlap_sec": 6.0,
        "fade_out_curve": 1.4,
        "fade_in_time_pct": 40.0,
        "min_track_duration_sec": 0.0,
    },
    # Silence trimming only: removes dead air on both ends with zero overlap between tracks.
    "gap_killer": {
        "auto_mix": False,
        "trigger_db": -46.0,
        "min_overlap_sec": 0.0,
        "max_overlap_sec": 0.0,
        "fade_out_curve": 1.0,
        "fade_in_time_pct": 0.0,
        "min_track_duration_sec": 0.0,
    },
}


@dataclass(slots=True)
class LevelCrossfadeConfig:
    """
    Parameters that vary across level-triggered presets and custom tuning controls.

    Defaults produce radio-style transitions: the engine cues the incoming track once the
    outgoing level drops 25 dB below its own peak, trims dead silence on both sides while
    keeping quiet intros intact, and starts the incoming track immediately at full volume
    while the outgoing track fades smoothly underneath.
    """

    preset: str = DEFAULT_LEVEL_CROSSFADE_PRESET
    auto_mix: bool = True
    trigger_db: float = float(DEFAULT_LEVEL_CROSSFADE_TRIGGER_DB)
    min_overlap_sec: float = DEFAULT_MIN_OVERLAP_SEC
    max_overlap_sec: float = DEFAULT_LEVEL_CROSSFADE_MAX_OVERLAP
    fade_out_curve: float = DEFAULT_LEVEL_CROSSFADE_FADE_OUT_CURVE
    fade_in_time_pct: float = float(DEFAULT_LEVEL_CROSSFADE_FADE_IN_PCT)
    min_track_duration_sec: float = 0.0

    @classmethod
    def from_preset(
        cls,
        preset_name: str,
        overrides: dict[str, Any] | None = None,
    ) -> LevelCrossfadeConfig:
        """
        Build a configuration from a named preset plus optional field overrides.

        :param preset_name: Key from ``LEVEL_CROSSFADE_PRESETS``.
        :param overrides: Optional mapping of dataclass field overrides.
        """
        key = preset_name.lower().strip()
        resolved = key if key in LEVEL_CROSSFADE_PRESETS else DEFAULT_LEVEL_CROSSFADE_PRESET
        params: dict[str, Any] = dict(LEVEL_CROSSFADE_PRESETS[resolved])
        params["preset"] = resolved
        if overrides:
            valid_fields = {f.name for f in fields(cls)}
            params.update(
                {
                    name: value
                    for name, value in overrides.items()
                    if name in valid_fields and name != "preset"
                }
            )
        return cls(**params)


@dataclass(slots=True)
class LevelTransitionPlan:
    """
    Exact frame-level transition plan for one track boundary.

    A boundary splits the outgoing track's held-back tail into three regions:
      1. ``pre_frames``: played completely untouched before the incoming track begins.
      2. ``overlap_frames``: blended with the incoming track's start (after skipping
         ``fadein_trim_frames`` of leading silence).
      3. ``trailing_silence_frames``: silent frames stripped from the end of the tail.
    """

    sample_rate: int
    total_out_frames: int
    pre_frames: int
    overlap_frames: int
    usable_out_frames: int
    trailing_silence_frames: int
    fadein_trim_frames: int
    tail_ref_db: float
    effective_trigger_db: float
    in_peak_db: float
    short_track_bypass: bool = False

    @property
    def pre_seconds(self) -> float:
        """Return duration in seconds played untouched before the overlap."""
        return self.pre_frames / self.sample_rate

    @property
    def overlap_seconds(self) -> float:
        """Return duration in seconds of the crossfade overlap."""
        return self.overlap_frames / self.sample_rate

    @property
    def trailing_silence_seconds(self) -> float:
        """Return duration in seconds of trailing silence removed from the outgoing tail."""
        return self.trailing_silence_frames / self.sample_rate

    @property
    def fadein_trim_seconds(self) -> float:
        """Return duration in seconds of leading silence removed from the incoming head."""
        return self.fadein_trim_frames / self.sample_rate


def level_crossfade_config_from_mass(mass: MusicAssistant) -> LevelCrossfadeConfig:
    """
    Build a ``LevelCrossfadeConfig`` from the live Player Queues settings.

    :param mass: The Music Assistant instance to read configuration from.
    """
    preset = (
        str(_get_raw_config(mass, CONF_LEVEL_CROSSFADE_PRESET, DEFAULT_LEVEL_CROSSFADE_PRESET))
        .lower()
        .strip()
        or DEFAULT_LEVEL_CROSSFADE_PRESET
    )
    if preset != LEVEL_CROSSFADE_PRESET_CUSTOM:
        return LevelCrossfadeConfig.from_preset(preset)

    max_overlap = _read_float(
        mass,
        CONF_LEVEL_CROSSFADE_MAX_OVERLAP,
        DEFAULT_LEVEL_CROSSFADE_MAX_OVERLAP,
        lo=0.0,
        hi=float(LEVEL_CROSSFADE_LOOKAHEAD),
    )
    return LevelCrossfadeConfig(
        preset=LEVEL_CROSSFADE_PRESET_CUSTOM,
        auto_mix=max_overlap > 0.0,
        trigger_db=_read_float(
            mass,
            CONF_LEVEL_CROSSFADE_TRIGGER_DB,
            DEFAULT_LEVEL_CROSSFADE_TRIGGER_DB,
            lo=-48.0,
            hi=-1.0,
        ),
        min_overlap_sec=min(DEFAULT_MIN_OVERLAP_SEC, max_overlap) if max_overlap > 0.0 else 0.0,
        max_overlap_sec=max_overlap,
        fade_out_curve=_read_float(
            mass,
            CONF_LEVEL_CROSSFADE_FADE_OUT_CURVE,
            DEFAULT_LEVEL_CROSSFADE_FADE_OUT_CURVE,
            lo=1.0,
            hi=4.0,
        ),
        fade_in_time_pct=_read_float(
            mass,
            CONF_LEVEL_CROSSFADE_FADE_IN_PCT,
            DEFAULT_LEVEL_CROSSFADE_FADE_IN_PCT,
            lo=0.0,
            hi=100.0,
        ),
    )


def _get_raw_config(mass: MusicAssistant, key: str, default: Any) -> Any:
    """Read a Player Queues core config value with fallback to ``default``."""
    val = mass.config.get_raw_core_config_value(CONF_PLAYER_QUEUES, key, default)
    return default if val is None else val


def _read_float(
    mass: MusicAssistant,
    key: str,
    default: float,
    *,
    lo: float | None = None,
    hi: float | None = None,
) -> float:
    """Read a numeric Player Queues config value and clamp it to optional bounds."""
    val = float(_get_raw_config(mass, key, default))
    if lo is not None:
        val = max(lo, val)
    if hi is not None:
        val = min(hi, val)
    return val
