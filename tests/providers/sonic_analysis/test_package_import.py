"""Test what importing the Sonic Analysis package loads."""

from __future__ import annotations

import subprocess
import sys

MODEL_LIBRARIES = ("torch", "torchaudio", "librosa", "scipy")


def test_package_import_loads_no_model_libraries() -> None:
    """The package is imported before the hardware check, so it loads no model library."""
    script = (
        "import sys\n"
        "import music_assistant.providers.sonic_analysis\n"
        f"print(','.join(name for name in {MODEL_LIBRARIES!r} if name in sys.modules))"
    )

    # a fresh interpreter: this one has the libraries loaded by other tests
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=120
    )

    assert result.stdout.strip() == ""
