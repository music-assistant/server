"""Test what the Sonic Analysis package loads before its hardware check has passed."""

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

# prints the watched modules that are loaded after the import of the package, what a
# setup on a host that fails the hardware check did, and the watched modules after it
SCRIPT = f"""
import asyncio
import sys
from unittest.mock import MagicMock, patch

from music_assistant_models.errors import UnsupportedSystemError

from music_assistant.providers import sonic_analysis


def loaded() -> str:
    return ",".join(name for name in {WATCHED_MODULES!r} if name in sys.modules)


async def refused_setup() -> str:
    refusal = UnsupportedSystemError("too small")
    with patch.object(sonic_analysis, "verify_system_meets_requirements", side_effect=refusal):
        try:
            await sonic_analysis.setup(MagicMock(), MagicMock(), MagicMock())
        except UnsupportedSystemError:
            return "refused"
    return "set up"


print(loaded())
print(asyncio.run(refused_setup()))
print(loaded())
"""


def test_refused_setup_loads_no_model_libraries() -> None:
    """Neither the import of the package nor a refused setup loads a model library."""
    # a fresh interpreter: this one has the libraries loaded by other tests
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", SCRIPT], capture_output=True, text=True, check=True, timeout=120
    )

    assert result.stdout.splitlines() == ["", "refused", ""]
