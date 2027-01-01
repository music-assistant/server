"""On-device audio analysis: librosa scalars + Microsoft CLAP zero-shot, one audio load per track."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from music_assistant.helpers.util import import_module_in_thread
from music_assistant.models.audio_analysis_provider import host_can_analyse

from .remote_only import RemoteOnlySonicAnalysisProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

    from .provider import SonicAnalysisProvider

# Sonic Analysis runs on-device CLAP inference; gate it to capable hardware.
# 4GB nominal; the gate's tolerance (meets_memory_target) admits genuine 4GB hosts,
# which report ~3.8GB after the kernel/firmware reservation.
MIN_RAM_GB: float = 4.0
MIN_CPU_CORES: int = 2
# Below the recommended thresholds the provider still runs, but we surface an
# informational notice (see get_config_entries) as it may be tight under load.
RECOMMENDED_RAM_GB: float = 6.0
RECOMMENDED_CPU_CORES: int = 4


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> AudioAnalysisProvider:
    """Initialize provider instance with given configuration."""
    # Gate before importing the provider module so the heavy torch/librosa stack is
    # never imported on a host that does not meet the minimal requirements.
    if not await host_can_analyse(
        mass, feature_name="Sonic Analysis", min_memory_gb=MIN_RAM_GB, min_cpu_cores=MIN_CPU_CORES
    ):
        return RemoteOnlySonicAnalysisProvider(mass, manifest, config)
    # the torch/librosa stack takes many seconds to import, which would stall the event
    # loop for the whole duration, so hand it to the import thread like any other module
    module = await import_module_in_thread(".provider", "music_assistant.providers.sonic_analysis")
    return cast("SonicAnalysisProvider", module.SonicAnalysisProvider(mass, manifest, config))
