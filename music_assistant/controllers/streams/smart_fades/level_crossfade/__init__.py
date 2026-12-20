"""
Pure-NumPy level-triggered asymmetric crossfade engine for Smart Fades.

Package layout:
- ``config.py``: Built-in presets, ``LevelCrossfadeConfig``, ``LevelTransitionPlan``,
  and Music Assistant Player Queues config reader.
- ``dsp.py``: PCM decode/encode, sliding RMS loudness envelope, trailing/leading silence
  detection with quiet-intro protection, transition cue planning, gain curves, and soft limiting.
- ``fade.py``: Streaming ``LevelCrossFade(SmartFade)`` execution and ``build_level_crossfade``
  adapter called by ``SmartFadesMixer``.
"""

from __future__ import annotations

from music_assistant.controllers.streams.smart_fades.level_crossfade.config import (
    LEVEL_CROSSFADE_PRESETS,
    LevelCrossfadeConfig,
    LevelTransitionPlan,
    level_crossfade_config_from_mass,
)
from music_assistant.controllers.streams.smart_fades.level_crossfade.dsp import (
    SMOOTH_MS,
    analyze_incoming_head,
    apply_edge_ramp,
    build_fade_in_curve,
    build_fade_out_curve,
    db_to_linear,
    decode_pcm,
    detect_trailing_silence_cut,
    encode_pcm,
    linear_to_db,
    pcm_bytes_per_sample,
    plan_transition,
    soft_limit,
)
from music_assistant.controllers.streams.smart_fades.level_crossfade.fade import (
    LevelCrossFade,
    build_level_crossfade,
)

__all__ = [
    "LEVEL_CROSSFADE_PRESETS",
    "SMOOTH_MS",
    "LevelCrossFade",
    "LevelCrossfadeConfig",
    "LevelTransitionPlan",
    "analyze_incoming_head",
    "apply_edge_ramp",
    "build_fade_in_curve",
    "build_fade_out_curve",
    "build_level_crossfade",
    "db_to_linear",
    "decode_pcm",
    "detect_trailing_silence_cut",
    "encode_pcm",
    "level_crossfade_config_from_mass",
    "linear_to_db",
    "pcm_bytes_per_sample",
    "plan_transition",
    "soft_limit",
]
