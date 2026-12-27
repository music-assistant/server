"""Tests for the base image build workflow."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[2]
BUILD_BASE_IMAGE_WORKFLOW = ROOT / ".github" / "workflows" / "build-base-image.yml"
IMAGE = "ghcr.io/music-assistant/base:1.7.5"
# answers `docker buildx imagetools inspect $IMAGE` with STUB_ERROR, or as an existing image
STUB_DOCKER = """#!/bin/sh
[ "$*" = "buildx imagetools inspect $IMAGE" ] || exit 2
[ -z "$STUB_ERROR" ] && exit 0
echo "$STUB_ERROR" >&2
exit 1
"""
UNREACHABLE = (
    'ERROR: failed to do request: Head "https://ghcr.io/v2/music-assistant/base/manifests/1.7.5": '
    "dial tcp: lookup ghcr.io: no such host"
)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (None, f"::error::{IMAGE} already exists, pick the next version"),
        (f"ERROR: {IMAGE}: not found", None),
        (UNREACHABLE, f"::error::Could not check whether {IMAGE} exists: {UNREACHABLE}"),
    ],
    ids=["exists", "missing", "unreachable"],
)
def test_build_only_starts_when_the_registry_lacks_the_version(
    tmp_path: Path, error: str | None, message: str | None
) -> None:
    """A version is built only when the registry answers that it does not exist."""
    returncode, log = _run_existing_version_check(tmp_path, error)

    if message is None:
        assert returncode == 0, log
    else:
        assert returncode == 1
        assert message in log


def _run_existing_version_check(tmp_path: Path, error: str | None) -> tuple[int, str]:
    workflow: dict[str, Any] = yaml.safe_load(BUILD_BASE_IMAGE_WORKFLOW.read_text(encoding="utf-8"))
    step = next(
        step
        for step in workflow["jobs"]["build-base-image"]["steps"]
        if step.get("name") == "Refuse an existing version"
    )
    stub = tmp_path / "docker"
    stub.write_text(STUB_DOCKER, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    result = subprocess.run(  # noqa: S603
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],  # noqa: S607
        capture_output=True,
        check=False,
        env={
            **os.environ,
            "PATH": os.pathsep.join([str(tmp_path), os.environ["PATH"]]),
            "IMAGE": IMAGE,
            "STUB_ERROR": error or "",
        },
        text=True,
    )
    return result.returncode, result.stdout + result.stderr
