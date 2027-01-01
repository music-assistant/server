"""Smart Fades audio analysis provider."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from music_assistant_models.errors import UnsupportedSystemError

from music_assistant.helpers.util import import_module_in_thread, system_meets_requirements
from music_assistant.models.audio_analysis_provider import host_can_analyse

from .remote_only import RemoteOnlySmartFadesProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.enums import ProviderFeature
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

    from .provider import SmartFadesProvider

SUPPORTED_FEATURES: set[ProviderFeature] = set()

# Smart Fades runs on-device ML (torch) inference; gate it to capable hardware.
# 4GB nominal, matching the Balanced buffer threshold (the minimum buffer smart crossfade needs to
# use the analysis). The gate applies meets_memory_target()'s tolerance, so a genuine 4GB host
# (which reports ~3.8GB after the kernel/firmware reservation) still passes.
MIN_RAM_GB = 4.0
MIN_CPU_CORES = 2
# Below the recommended thresholds the provider still runs, but we surface an
# informational notice (see get_config_entries) as it may be tight under load.
RECOMMENDED_RAM_GB = 6.0
RECOMMENDED_CPU_CORES = 4


async def setup(
    mass: MusicAssistant,
    manifest: ProviderManifest,
    config: ProviderConfig,
    *,
    auto_setup: bool = False,
) -> AudioAnalysisProvider:
    """Set up the Smart Fades provider."""
    if auto_setup and not system_meets_requirements(
        min_memory_gb=RECOMMENDED_RAM_GB, min_cpu_cores=RECOMMENDED_CPU_CORES
    ):
        # Before the minimum gate, so a refused automatic setup never spawns the ML probe.
        msg = (
            f"Smart Fades is not enabled automatically below the recommended hardware "
            f"({RECOMMENDED_RAM_GB:.0f}GB RAM, {RECOMMENDED_CPU_CORES} CPU cores)"
        )
        raise UnsupportedSystemError(msg)
    # Gate before importing the provider module so the heavy torch/beat_this stack is
    # never imported on a host that does not meet the minimal requirements.
    if not await host_can_analyse(
        mass, feature_name="Smart Fades", min_memory_gb=MIN_RAM_GB, min_cpu_cores=MIN_CPU_CORES
    ):
        return RemoteOnlySmartFadesProvider(mass, manifest, config, SUPPORTED_FEATURES)
    # the torch/beat_this stack takes many seconds to import, which would stall the event
    # loop for the whole duration, so hand it to the import thread like any other module
    module = await import_module_in_thread(".provider", "music_assistant.providers.smart_fades")
    return cast(
        "SmartFadesProvider", module.SmartFadesProvider(mass, manifest, config, SUPPORTED_FEATURES)
    )
