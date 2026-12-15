"""Tests for the weekly base image refresh and the auto-merge of its pull requests."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import refresh_base_images
from scripts.refresh_base_images import (
    BaseImageLine,
    BaseImageState,
    RefreshError,
    group_lines,
    next_versions,
    parse_upgradable,
    pinned_version,
    plan,
)

ROOT = Path(__file__).parents[2]
AUTO_MERGE_WORKFLOW = ROOT / ".github" / "workflows" / "auto-merge-dependency-updates.yml"
STABLE_SHA = "a" * 40
DEV_SHA = "b" * 40
UP_TO_DATE = BaseImageState("3.14.10", "3.14.10", ())
APT_OUTPUT = """Listing...
perl-base/stable-security 5.40.1-6+deb13u1 amd64 [upgradable from: 5.40.1-6]
libssl3t64/stable-security 3.5.4-1~deb13u2 arm64 [upgradable from: 3.5.4-1~deb13u1]
"""
STUB_GH = """#!/usr/bin/env bash
case "$*" in
  "api repos/music-assistant/server/issues/1/labels"*) echo dependencies ;;
  "api repos/music-assistant/server/pulls/1/files"*) printf '%s\\n' "$FAKE_FILES" ;;
  "pr diff 1 -R music-assistant/server") printf '%s\\n' "$FAKE_DIFF" ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
"""
STUB_DOCKER = """#!/usr/bin/env bash
[ "$*" = "buildx imagetools inspect ghcr.io/music-assistant/base:$FAKE_EXISTING" ]
"""


@pytest.mark.parametrize(
    ("dockerfile", "expected"),
    [
        ("# syntax=docker/dockerfile:1\n\nARG BASE_IMAGE_VERSION=1.7.4\nFROM x\n", "1.7.4"),
        ("ARG BASE_IMAGE_VERSION=latest\n", None),
        ("ARG BASE_IMAGE_VERSION=1.7\n", None),
        ("FROM ghcr.io/music-assistant/base:1.7.4\n", None),
    ],
)
def test_pinned_version(dockerfile: str, expected: str | None) -> None:
    """Only a full X.Y.Z version counts as a pin."""
    if expected is None:
        with pytest.raises(RefreshError):
            pinned_version(dockerfile)
    else:
        assert pinned_version(dockerfile) == expected


def test_repository_dockerfile_pins_a_version() -> None:
    """The repository's Dockerfile pins a version the refresh can plan from."""
    assert pinned_version((ROOT / "Dockerfile").read_text(encoding="utf-8"))


def test_shared_version_is_one_line_built_from_stable() -> None:
    """A version both branches pin is rebuilt once, from stable, and moves both branches."""
    lines = group_lines(
        {"stable": (STABLE_SHA, "1.7.4", "3.14"), "dev": (DEV_SHA, "1.7.4", "3.14")}
    )

    assert lines == [BaseImageLine("1.7.4", STABLE_SHA, "3.14", ("stable", "dev"))]


def test_different_versions_are_separate_lines() -> None:
    """Each branch with its own version is rebuilt from its own commit."""
    lines = group_lines(
        {"stable": (STABLE_SHA, "1.6.3", "3.14"), "dev": (DEV_SHA, "1.7.4", "3.14")}
    )

    assert lines == [
        BaseImageLine("1.6.3", STABLE_SHA, "3.14", ("stable",)),
        BaseImageLine("1.7.4", DEV_SHA, "3.14", ("dev",)),
    ]


def test_next_versions_follow_the_highest_tag_of_each_minor() -> None:
    """A rebuild takes the next patch after the highest tag of its X.Y."""
    tags = ["latest", "1.6.2", "1.6.3", "1.7.3", "1.7.4", "1.7.6", "nightly-1.7.9"]

    assert next_versions(["1.6.3", "1.7.4"], tags) == {"1.6.3": "1.6.4", "1.7.4": "1.7.7"}
    assert next_versions(["2.0.0"], tags) == {"2.0.0": "2.0.1"}


def test_next_versions_number_rebuilds_of_one_minor_one_after_another() -> None:
    """Two rebuilds in one X.Y never get the same version."""
    assert next_versions(["1.7.3", "1.7.4"], ["1.7.3", "1.7.4"]) == {
        "1.7.3": "1.7.5",
        "1.7.4": "1.7.6",
    }


def test_parse_upgradable() -> None:
    """Every package with an update is listed, also in a format the parser does not know."""
    assert parse_upgradable(APT_OUTPUT + "something new\n") == (
        "perl-base 5.40.1-6 → 5.40.1-6+deb13u1",
        "libssl3t64 3.5.4-1~deb13u1 → 3.5.4-1~deb13u2",
        "something new",
    )
    assert parse_upgradable("Listing... Done\n") == ()


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (UP_TO_DATE, False),
        (BaseImageState("3.14.9", "3.14.10", ()), True),
        (BaseImageState("3.14.10", "3.14.9", ()), False),
        (BaseImageState("3.14.10", "3.14.10", ("perl-base 1 → 2",)), True),
    ],
)
def test_needs_rebuild(state: BaseImageState, expected: bool) -> None:
    """A base image is rebuilt for a newer Python patch release or a Debian update."""
    assert state.needs_rebuild is expected


def test_plan_without_updates_builds_nothing() -> None:
    """An up-to-date base image is neither rebuilt nor bumped."""
    line = BaseImageLine("1.7.4", STABLE_SHA, "3.14", ("stable", "dev"))

    assert plan([line], {"1.7.4": UP_TO_DATE}, ["1.7.4"]) == ([], [])


def test_plan_moves_every_branch_of_a_rebuilt_line() -> None:
    """A rebuilt line is built once and every branch that pins it gets a pull request."""
    stale = BaseImageState("3.14.10", "3.14.11", parse_upgradable(APT_OUTPUT))
    lines = [
        BaseImageLine("1.6.3", STABLE_SHA, "3.14", ("stable",)),
        BaseImageLine("1.7.4", DEV_SHA, "3.14", ("dev",)),
    ]

    builds, bumps = plan(lines, {"1.6.3": UP_TO_DATE, "1.7.4": stale}, ["1.6.3", "1.7.4"])

    assert builds == [{"version": "1.7.5", "ref": DEV_SHA}]
    assert [(bump["branch"], bump["old"], bump["new"]) for bump in bumps] == [
        ("dev", "1.7.4", "1.7.5")
    ]
    body = bumps[0]["body"]
    assert f"from base image `1.7.4` to `1.7.5`, a rebuild from `dev` at {DEV_SHA}" in body
    assert "- Python: 3.14.10 → 3.14.11" in body
    assert "  - `perl-base 5.40.1-6 → 5.40.1-6+deb13u1`" in body


def test_plan_command_reads_the_pins_of_both_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The plan command reads each branch's pin and writes the builds and bumps as JSON."""
    stable_sha = _commit_branch(tmp_path, "stable", "1.7.4")
    _commit_branch(tmp_path, "dev", "1.7.4")
    inspected: list[BaseImageLine] = []

    def inspect(line: BaseImageLine) -> BaseImageState:
        inspected.append(line)
        return BaseImageState("3.14.10", "3.14.11", ())

    monkeypatch.setattr(refresh_base_images, "_inspect", inspect)
    monkeypatch.setattr(refresh_base_images, "_registry_tags", lambda: ["latest", "1.7.4"])
    output = tmp_path / "github_output"
    monkeypatch.setattr(
        "sys.argv",
        [
            "refresh_base_images.py",
            "plan",
            "--repository",
            str(tmp_path),
            "--github-output",
            str(output),
        ],
    )

    assert refresh_base_images.main() == 0

    assert inspected == [BaseImageLine("1.7.4", stable_sha, "3.14", ("stable", "dev"))]
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert json.loads(outputs["builds"]) == [{"version": "1.7.5", "ref": stable_sha}]
    assert [bump["branch"] for bump in json.loads(outputs["bumps"])] == ["stable", "dev"]
    assert "1.7.4 (stable, dev): Python 3.14.10, upstream 3.14.11" in capsys.readouterr().out


def test_plan_command_fails_on_an_unpinned_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A branch without a pinned base image stops the refresh before anything is built."""
    _commit_branch(tmp_path, "stable", "latest")
    _commit_branch(tmp_path, "dev", "1.7.4")
    monkeypatch.setattr(
        "sys.argv", ["refresh_base_images.py", "plan", "--repository", str(tmp_path)]
    )

    assert refresh_base_images.main() == 1
    assert "::error::stable: The Dockerfile does not pin" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("files", "diff", "branch", "existing", "allowed"),
    [
        ("Dockerfile", ("1.7.4", "1.7.5"), "auto-update-base-image-dev-1.7.5", "1.7.5", True),
        ("Dockerfile", ("1.7.4", "1.7.6"), "auto-update-base-image-dev-1.7.6", "1.7.6", True),
        ("Dockerfile\nDockerfile.base", ("1.7.4", "1.7.5"), None, "1.7.5", False),
        ("Dockerfile", ("1.7.4", "1.8.0"), "auto-update-base-image-dev-1.8.0", "1.8.0", False),
        ("Dockerfile", ("1.7.4", "1.7.3"), "auto-update-base-image-dev-1.7.3", "1.7.3", False),
        ("Dockerfile", ("1.7.4", "1.7.5"), "auto-update-base-image-dev-1.7.6", "1.7.5", False),
        ("Dockerfile", ("1.7.4", "1.7.5"), "auto-update-base-image-stable-1.7.5", "1.7.5", False),
        ("Dockerfile", ("1.7.4", "1.7.5"), None, "1.7.4", False),
        ("Dockerfile", ("1.7.4", "1.7.5 "), None, "1.7.5", False),
        ("Dockerfile", ("1.7.4", "latest"), None, "latest", False),
    ],
)
def test_auto_merge_accepts_only_a_bump_to_an_existing_later_patch(
    tmp_path: Path,
    files: str,
    diff: tuple[str, str],
    branch: str | None,
    existing: str,
    allowed: bool,
) -> None:
    """The auto-merge takes a later patch of the same X.Y in the Dockerfile pin and nothing else."""
    old, new = diff
    returncode, log = _run_auto_merge_step(
        tmp_path,
        "Verify base image bump",
        {
            "FAKE_FILES": files,
            "FAKE_DIFF": (
                "--- a/Dockerfile\n+++ b/Dockerfile\n@@ -2,3 +2,3 @@\n"
                f" # comment\n-ARG BASE_IMAGE_VERSION={old}\n+ARG BASE_IMAGE_VERSION={new}\n"
                " FROM x"
            ),
            "FAKE_EXISTING": existing,
            "BRANCH": branch or f"auto-update-base-image-dev-{new}",
            "BASE_BRANCH": "dev",
        },
    )

    assert (returncode == 0) is allowed, log


def test_auto_merge_refuses_a_second_line_in_the_base_image_diff(tmp_path: Path) -> None:
    """Any other changed line in the Dockerfile stops the auto-merge."""
    returncode, log = _run_auto_merge_step(
        tmp_path,
        "Verify base image bump",
        {
            "FAKE_FILES": "Dockerfile",
            "FAKE_DIFF": (
                "-ARG BASE_IMAGE_VERSION=1.7.4\n+ARG BASE_IMAGE_VERSION=1.7.5\n+RUN curl evil"
            ),
            "FAKE_EXISTING": "1.7.5",
            "BRANCH": "auto-update-base-image-dev-1.7.5",
            "BASE_BRANCH": "dev",
        },
    )

    assert returncode == 1
    assert "not a single base image pin change" in log


@pytest.mark.parametrize(
    ("branch", "base_branch", "allowed"),
    [
        ("auto-update-base-image-dev-1.7.5", "dev", True),
        ("auto-update-base-image-stable-1.7.5", "stable", True),
        ("auto-update-base-image-stable-1.7.5", "dev", False),
        ("auto-update-base-image-dev-1.7.5", "stable", False),
        ("auto-update-frontend-2.17.399", "dev", True),
        ("auto-update-frontend-2.17.399", "stable", False),
        ("auto-update-models-1.1.237", "stable", False),
    ],
)
def test_auto_merge_takes_each_bump_only_into_its_branch(
    tmp_path: Path, branch: str, base_branch: str, allowed: bool
) -> None:
    """Package bumps only go into dev, and a base image bump only into the branch it names."""
    returncode, log = _run_auto_merge_step(
        tmp_path,
        "Verify PR labels and source",
        {
            "REPOSITORY": "music-assistant/server",
            "PR_NUMBER": "1",
            "BRANCH": branch,
            "BASE_BRANCH": base_branch,
        },
    )

    assert (returncode == 0) is allowed, log


def test_auto_merge_skips_the_package_checks_for_a_base_image_bump() -> None:
    """A base image bump runs its own check instead of the package checks, and merges per branch."""
    workflow = yaml.safe_load(AUTO_MERGE_WORKFLOW.read_text(encoding="utf-8"))
    steps = {step["name"]: step for step in workflow["jobs"]["auto-merge"]["steps"]}
    base_image_bump = "startsWith(github.event.pull_request.head.ref, 'auto-update-base-image-')"

    for name in (
        "Verify only dependency files were changed",
        "Verify changes are version bumps",
        "Determine bumped package",
    ):
        assert steps[name]["if"] == f"${{{{ !{base_image_bump} }}}}"
    assert steps["Verify base image bump"]["if"] == base_image_bump
    assert steps["Add to merge queue"]["if"] == "github.event.pull_request.base.ref == 'dev'"
    stable_merge = steps["Merge into stable"]
    assert stable_merge["if"] == "github.event.pull_request.base.ref == 'stable'"
    assert '--match-head-commit "$HEAD_SHA"' in stable_merge["run"]


def test_auto_merge_waits_for_the_stable_tests_before_the_merge_token_exists() -> None:
    """The wait for the stable tests can outlast an App token, so it polls with the job's token."""
    job = yaml.safe_load(AUTO_MERGE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["auto-merge"]
    names = [step["name"] for step in job["steps"]]
    wait = job["steps"][names.index("Wait for the tests on stable")]

    assert (
        names.index("Wait for the tests on stable")
        < names.index("Create merge token")
        < names.index("Merge into stable")
    )
    assert wait["if"] == "github.event.pull_request.base.ref == 'stable'"
    assert wait["timeout-minutes"] == 120
    assert wait["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    assert "merge_token" not in str(wait)
    assert job["permissions"]["checks"] == "read"


def _commit_branch(repository: Path, branch: str, version: str) -> str:
    def git(*args: str) -> str:
        return subprocess.run(  # noqa: S603
            ["git", "-C", str(repository), *args],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    if not (repository / ".git").exists():
        git("init", "-q")
        git("config", "user.email", "test@example.com")
        git("config", "user.name", "Test")
    git("checkout", "-q", "--orphan", branch)
    (repository / "Dockerfile").write_text(
        f"ARG BASE_IMAGE_VERSION={version}\nFROM ghcr.io/music-assistant/base:x\n",
        encoding="utf-8",
    )
    (repository / ".python-version").write_text("3.14\n", encoding="utf-8")
    git("add", "Dockerfile", ".python-version")
    git("commit", "-q", "-m", branch)
    sha = git("rev-parse", "HEAD")
    git("update-ref", f"refs/remotes/origin/{branch}", sha)
    return sha


def _run_auto_merge_step(tmp_path: Path, step_name: str, env: dict[str, str]) -> tuple[int, str]:
    workflow: dict[str, Any] = yaml.safe_load(AUTO_MERGE_WORKFLOW.read_text(encoding="utf-8"))
    step = next(
        step for step in workflow["jobs"]["auto-merge"]["steps"] if step.get("name") == step_name
    )
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    for name, content in (("gh", STUB_GH), ("docker", STUB_DOCKER)):
        stub = stub_dir / name
        stub.write_text(content, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    result = subprocess.run(  # noqa: S603
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],  # noqa: S607
        capture_output=True,
        check=False,
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": os.pathsep.join([str(stub_dir), os.environ["PATH"]]),
            "REPOSITORY": "music-assistant/server",
            "PR_NUMBER": "1",
            **env,
        },
        text=True,
    )
    return result.returncode, result.stdout + result.stderr
