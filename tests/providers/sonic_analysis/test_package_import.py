"""Test what the Sonic Analysis package loads on a host that fails its hardware check."""

from __future__ import annotations

import subprocess
import sys

WATCHED_MODULES = (
    "music_assistant.providers.sonic_analysis.provider",
    "torch",
    "torchaudio",
    "librosa",
    "scipy",
)

# prints the watched modules that are loaded after the import of the package, what a setup
# on a host that fails the hardware check did without and with a paired analysis worker,
# and the watched modules after these
SCRIPT = f"""
import asyncio
import sys
from unittest.mock import MagicMock, patch

from music_assistant_models.errors import UnsupportedSystemError

from music_assistant.providers import sonic_analysis

HARDWARE_CHECK = "music_assistant.models.audio_analysis_provider.verify_system_meets_requirements"


def loaded() -> str:
    return ",".join(name for name in {WATCHED_MODULES!r} if name in sys.modules)


async def setup_on_a_host_that_can_not_analyse(paired_workers: list[MagicMock]) -> str:
    mass = MagicMock()
    mass.streams.audio_analysis.worker_pool.workers = paired_workers
    manifest = MagicMock(domain="sonic_analysis")
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    with patch(HARDWARE_CHECK, side_effect=UnsupportedSystemError("too small")):
        try:
            provider = await sonic_analysis.setup(mass, manifest, config)
        except UnsupportedSystemError:
            return "refused"
    return type(provider).__name__


print(loaded())
print(asyncio.run(setup_on_a_host_that_can_not_analyse([])))
print(asyncio.run(setup_on_a_host_that_can_not_analyse([MagicMock()])))
print(loaded())
"""


def test_setup_on_a_host_that_can_not_analyse_loads_no_model_libraries() -> None:
    """Refused or loaded for an analysis worker, the provider brings in no model library."""
    # a fresh interpreter: this one has the libraries loaded by other tests
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", SCRIPT], capture_output=True, text=True, check=True, timeout=120
    )

    assert result.stdout.splitlines() == ["", "refused", "RemoteOnlySonicAnalysisProvider", ""]
