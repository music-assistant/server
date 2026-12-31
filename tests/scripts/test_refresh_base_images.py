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
    BackportBranch,
    BaseImageLine,
    BaseImageState,
    RefreshError,
    group_lines,
    next_stable_patch,
    next_versions,
    parse_upgradable,
    pinned_version,
    plan,
)

ROOT = Path(__file__).parents[2]
AUTO_MERGE_WORKFLOW = ROOT / ".github" / "workflows" / "auto-merge-dependency-updates.yml"
REFRESH_WORKFLOW = ROOT / ".github" / "workflows" / "refresh-base-images.yml"
STABLE_SHA = "a" * 40
DEV_SHA = "b" * 40
NEW_BACKPORT = BackportBranch("2.11.2", exists=False)
OPEN_BACKPORT = BackportBranch("2.11.2", exists=True)
STALE = BaseImageState("3.14.10", "3.14.11", ())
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


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        (["2.12.0b3", "2.12.0.dev2026122205", "2.11.1", "2.11.0", "2.10.0"], "2.11.2"),
        (["v2.11.1", "2.12.0rc1", "2.11.0"], "2.11.2"),
        (["2.11.0rc2", "2.11.0", "2.10.12"], "2.11.1"),
    ],
)
def test_next_stable_patch_follows_the_newest_release_tag(tags: list[str], expected: str) -> None:
    """The next patch release follows the newest X.Y.Z tag, with or without a leading v."""
    assert next_stable_patch(tags) == expected


def test_next_stable_patch_needs_a_release_tag() -> None:
    """Without a release tag on stable there is no backport branch to move."""
    with pytest.raises(RefreshError, match="stable has no release tag"):
        next_stable_patch(["2.12.0b3", "latest"])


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

    assert plan([line], {"1.7.4": UP_TO_DATE}, ["1.7.4"], NEW_BACKPORT) == ([], [], [])


def test_plan_moves_dev_through_a_pull_request() -> None:
    """A rebuilt line that only dev pins is built from dev and moves dev in a pull request."""
    stale = BaseImageState("3.14.10", "3.14.11", parse_upgradable(APT_OUTPUT))
    lines = [
        BaseImageLine("1.6.3", STABLE_SHA, "3.14", ("stable",)),
        BaseImageLine("1.7.4", DEV_SHA, "3.14", ("dev",)),
    ]

    builds, bumps, backports = plan(
        lines, {"1.6.3": UP_TO_DATE, "1.7.4": stale}, ["1.6.3", "1.7.4"], NEW_BACKPORT
    )

    assert builds == [{"version": "1.7.5", "ref": DEV_SHA}]
    assert backports == []
    assert [(bump["branch"], bump["old"], bump["new"]) for bump in bumps] == [
        ("dev", "1.7.4", "1.7.5")
    ]
    body = bumps[0]["body"]
    assert f"from base image `1.7.4` to `1.7.5`, a rebuild from `dev` at {DEV_SHA}" in body
    assert "- Python: 3.14.10 → 3.14.11" in body
    assert "  - `perl-base 5.40.1-6 → 5.40.1-6+deb13u1`" in body


def test_plan_moves_the_next_stable_patch_release_on_its_backport_branch() -> None:
    """The stable side gets a commit on the backport branch it was read from, no pull request."""
    stale = BaseImageState("3.14.10", "3.14.10", parse_upgradable(APT_OUTPUT))
    lines = [
        BaseImageLine("1.7.4", STABLE_SHA, "3.14", ("backport/2.11.2",)),
        BaseImageLine("1.8.0", DEV_SHA, "3.14", ("dev",)),
    ]

    builds, bumps, backports = plan(
        lines, {"1.7.4": stale, "1.8.0": UP_TO_DATE}, ["1.7.4", "1.8.0"], OPEN_BACKPORT
    )

    assert builds == [{"version": "1.7.5", "ref": STABLE_SHA}]
    assert bumps == []
    message = backports[0].pop("message")
    assert backports == [
        {
            "branch": "backport/2.11.2",
            "release": "2.11.2",
            "old": "1.7.4",
            "new": "1.7.5",
        }
    ]
    assert isinstance(message, str)
    title, body = message.split("\n\n", 1)
    assert title == "⬆️ Update base image to 1.7.5"
    assert f"a rebuild from `backport/2.11.2` at {STABLE_SHA}" in body
    assert "- Python: 3.14.10 (unchanged)" in body
    assert "  - `libssl3t64 3.5.4-1~deb13u1 → 3.5.4-1~deb13u2`" in body


def test_plan_moves_a_shared_version_on_both_sides() -> None:
    """A version both sides pin is built once and moves dev and the backport branch."""
    lines = [BaseImageLine("1.7.4", STABLE_SHA, "3.14", ("stable", "dev"))]

    builds, bumps, backports = plan(lines, {"1.7.4": STALE}, ["1.7.4"], NEW_BACKPORT)

    assert builds == [{"version": "1.7.5", "ref": STABLE_SHA}]
    assert [(bump["branch"], bump["new"]) for bump in bumps] == [("dev", "1.7.5")]
    assert f"a rebuild from `stable` at {STABLE_SHA}" in bumps[0]["body"]
    assert [(entry["branch"], entry["new"]) for entry in backports] == [
        ("backport/2.11.2", "1.7.5")
    ]
    assert f"a rebuild from `stable` at {STABLE_SHA}" in str(backports[0]["message"])


@pytest.mark.parametrize(
    ("backport_pin", "expected_lines"),
    [
        (None, [("1.7.4", "stable", ("stable", "dev"))]),
        ("1.7.4", [("1.7.4", "backport", ("backport/2.11.2", "dev"))]),
        (
            "1.7.5",
            [
                ("1.7.5", "backport", ("backport/2.11.2",)),
                ("1.7.4", "dev", ("dev",)),
            ],
        ),
    ],
    ids=["no backport branch", "backport branch", "backport branch with its own pin"],
)
def test_plan_command_reads_the_next_stable_patch_release_and_dev(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    backport_pin: str | None,
    expected_lines: list[tuple[str, str, tuple[str, ...]]],
) -> None:
    """The plan command reads the backport branch of the next stable patch release, else stable."""
    shas = {
        "stable": _commit_branch(
            tmp_path, "stable", "1.7.4", tags=("2.11.0rc2", "2.11.0", "2.11.1")
        ),
        "dev": _commit_branch(tmp_path, "dev", "1.7.4", tags=("2.12.0b3", "2.11.5")),
    }
    if backport_pin is not None:
        shas["backport"] = _commit_branch(tmp_path, "backport/2.11.2", backport_pin)
    inspected: list[BaseImageLine] = []

    def inspect(line: BaseImageLine) -> BaseImageState:
        inspected.append(line)
        return STALE

    monkeypatch.setattr(refresh_base_images, "_inspect", inspect)
    monkeypatch.setattr(refresh_base_images, "_registry_tags", lambda: ["1.7.4", "1.7.5"])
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

    assert inspected == [
        BaseImageLine(version, shas[sha], "3.14", branches)
        for version, sha, branches in expected_lines
    ]
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert [build["ref"] for build in json.loads(outputs["builds"])] == [
        shas[sha] for _version, sha, _branches in expected_lines
    ]
    assert [bump["branch"] for bump in json.loads(outputs["bumps"])] == ["dev"]
    backports = json.loads(outputs["backports"])
    assert [(entry["branch"], entry["release"]) for entry in backports] == [
        ("backport/2.11.2", "2.11.2")
    ]
    first_version, _sha, first_branches = expected_lines[0]
    assert f"{first_version} ({', '.join(first_branches)}): Python 3.14.10" in (
        capsys.readouterr().out
    )


def test_plan_command_fails_without_a_stable_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a release tag on stable the refresh stops before anything is built."""
    _commit_branch(tmp_path, "stable", "1.7.4", tags=("2.11.0rc1",))
    _commit_branch(tmp_path, "dev", "1.7.4")
    monkeypatch.setattr(
        "sys.argv", ["refresh_base_images.py", "plan", "--repository", str(tmp_path)]
    )

    assert refresh_base_images.main() == 1
    assert "::error::stable has no release tag" in capsys.readouterr().err


def test_plan_command_fails_on_an_unpinned_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A branch without a pinned base image stops the refresh before anything is built."""
    _commit_branch(tmp_path, "stable", "latest", tags=("2.11.1",))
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
    ("branch", "allowed"),
    [
        ("auto-update-base-image-dev-1.7.5", True),
        ("auto-update-base-image-stable-1.7.5", False),
        ("auto-update-frontend-2.17.399", True),
        ("auto-update-models-1.1.237", True),
        ("backport/2.11.2", False),
    ],
)
def test_auto_merge_takes_only_bump_branches_for_dev(
    tmp_path: Path, branch: str, allowed: bool
) -> None:
    """The auto-merge takes package bumps and a base image bump that names dev."""
    returncode, log = _run_auto_merge_step(
        tmp_path,
        "Verify PR labels and source",
        {
            "REPOSITORY": "music-assistant/server",
            "PR_NUMBER": "1",
            "BRANCH": branch,
            "BASE_BRANCH": "dev",
        },
    )

    assert (returncode == 0) is allowed, log


def test_auto_merge_skips_the_package_checks_for_a_base_image_bump() -> None:
    """A base image bump runs its own check instead of the package checks."""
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


def test_auto_merge_only_merges_into_dev() -> None:
    """Nothing reaches stable through the auto-merge: it only runs for pull requests into dev."""
    workflow = yaml.safe_load(AUTO_MERGE_WORKFLOW.read_text(encoding="utf-8"))
    # YAML reads the bare key `on` as True
    assert workflow[True]["pull_request"]["branches"] == ["dev"]


def test_refresh_moves_the_backport_branch_without_force_and_one_at_a_time() -> None:
    """The backport commit never overwrites the branch, nor races backport-to-stable.yml."""
    job = yaml.safe_load(REFRESH_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["backport"]
    push = next(step for step in job["steps"] if step.get("id") == "commit")["run"]

    assert job["concurrency"]["group"] == "backport-to-stable"
    assert job["concurrency"]["cancel-in-progress"] is False
    assert 'git push origin "HEAD:refs/heads/$BRANCH"' in push
    assert "--force" not in push
    assert "+HEAD" not in push


def test_refresh_finds_the_backport_branch_when_it_moves_the_pin() -> None:
    """The branch is looked up after the build, so one a backport created meanwhile is used."""
    job = yaml.safe_load(REFRESH_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["backport"]
    names = [step.get("name") for step in job["steps"]]
    checkout = next(step for step in job["steps"] if step.get("name") == "Check out stable")
    switch = next(
        step
        for step in job["steps"]
        if step.get("name") == "Switch to the backport branch when it exists"
    )

    assert checkout["with"]["ref"] == "stable"
    assert (
        names.index("Check out stable")
        < names.index(switch["name"])
        < names.index("Move the base image pin")
    )
    assert 'git ls-remote --exit-code --heads origin "refs/heads/$BRANCH"' in switch["run"]
    assert 'git checkout --quiet -B "$BRANCH" "origin/$BRANCH"' in switch["run"]


def _commit_branch(repository: Path, branch: str, version: str, tags: tuple[str, ...] = ()) -> str:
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
    for tag in tags:
        git("tag", tag, sha)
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
