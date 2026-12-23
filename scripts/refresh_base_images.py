"""
Plan the weekly refresh of the base images that ``dev`` and the next stable patch release pin.

``plan`` reads ``ARG BASE_IMAGE_VERSION`` from the ``Dockerfile`` of ``dev`` and of the next
stable patch release: its ``backport/<version>`` branch when that exists, otherwise ``stable``.
It rebuilds a pinned version when its Python is behind the newest upstream patch release or
its Debian packages have updates. It writes three JSON lists to ``$GITHUB_OUTPUT``:
``builds`` (the versions to build and the commit to build each from), ``bumps`` (the pull
request that moves the pin of ``dev``) and ``backports`` (the commit that moves the pin on
the backport branch of the next stable patch release).
"""

# ruff: noqa: T201

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

DEV_BRANCH = "dev"
STABLE_BRANCH = "stable"
BACKPORT_BRANCH = "backport/{version}"
REPOSITORY = "music-assistant/base"
IMAGE = f"ghcr.io/{REPOSITORY}"
PYTHON_IMAGE = "python:{version}-slim-trixie"
TIMEOUT = 30
BASE_IMAGE_ARG_PATTERN = re.compile(r"^ARG BASE_IMAGE_VERSION=(.*)$", re.MULTILINE)
VERSION_PATTERN = re.compile(r"^\d+\.\d+\.\d+$")
# a stable release tag, with or without a leading v
STABLE_TAG_PATTERN = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
UPGRADABLE_PATTERN = re.compile(
    r"^(?P<name>[^/\s]+)/\S+ (?P<new>\S+) \S+ \[upgradable from: (?P<old>[^\]]+)\]$"
)


class RefreshError(RuntimeError):
    """Report a branch or registry state the refresh cannot plan from."""


@dataclass(frozen=True)
class BackportBranch:
    """Describe the backport branch that collects the next stable patch release."""

    # version of the next stable patch release
    version: str
    exists: bool

    @property
    def name(self) -> str:
        """Return the name of the branch."""
        return BACKPORT_BRANCH.format(version=self.version)

    @property
    def source(self) -> str:
        """Return the branch the next stable patch release is read from."""
        return self.name if self.exists else STABLE_BRANCH


@dataclass(frozen=True)
class BaseImageLine:
    """Describe one pinned base image version and the branches that pin it."""

    version: str
    # the commit to rebuild the version from
    sha: str
    # the Python minor version of that commit (.python-version)
    python: str
    branches: tuple[str, ...]


@dataclass(frozen=True)
class BaseImageState:
    """Describe how far a base image is behind its upstream sources."""

    python_version: str
    latest_python_version: str
    # one "name old → new" entry per Debian package with an update
    upgradable: tuple[str, ...]

    @property
    def needs_rebuild(self) -> bool:
        """Return whether a rebuild would bring a newer Python or Debian package."""
        return _numeric_version(self.python_version) < _numeric_version(
            self.latest_python_version
        ) or bool(self.upgradable)


def pinned_version(dockerfile: str) -> str:
    """
    Return the base image version a Dockerfile pins.

    :param dockerfile: Content of the Dockerfile.
    """
    match = BASE_IMAGE_ARG_PATTERN.search(dockerfile)
    if match is None or not VERSION_PATTERN.fullmatch(match.group(1)):
        raise RefreshError("The Dockerfile does not pin ARG BASE_IMAGE_VERSION to a version")
    return match.group(1)


def next_stable_patch(tags: Iterable[str]) -> str:
    """
    Return the version of the next stable patch release.

    :param tags: Tags merged into stable, in ``git tag --sort=-v:refname`` order.
    """
    for tag in tags:
        if match := STABLE_TAG_PATTERN.fullmatch(tag):
            major, minor, patch = match.groups()
            return f"{major}.{minor}.{int(patch) + 1}"
    raise RefreshError("stable has no release tag")


def group_lines(pins: Mapping[str, tuple[str, str, str]]) -> list[BaseImageLine]:
    """
    Group branches by the base image version they pin.

    A version that more than one branch pins is built from the commit of the first of them.

    :param pins: Per branch: its commit, pinned version and Python minor.
    """
    lines: dict[str, BaseImageLine] = {}
    for branch, (sha, version, python) in pins.items():
        if version in lines:
            line = lines[version]
            lines[version] = BaseImageLine(version, line.sha, line.python, (*line.branches, branch))
        else:
            lines[version] = BaseImageLine(version, sha, python, (branch,))
    return list(lines.values())


def next_versions(versions: Iterable[str], tags: Iterable[str]) -> dict[str, str]:
    """
    Return the next free version for each version to rebuild.

    Each gets the next patch number of its ``X.Y`` after the highest existing tag, so two
    rebuilds in one ``X.Y`` are numbered one after another.

    :param versions: Versions to rebuild.
    :param tags: Existing tags of the base image.
    """
    highest: dict[str, int] = {}
    for tag in tags:
        if VERSION_PATTERN.fullmatch(tag):
            minor, patch = tag.rsplit(".", 1)
            highest[minor] = max(highest.get(minor, -1), int(patch))
    result: dict[str, str] = {}
    for version in versions:
        minor, patch = version.rsplit(".", 1)
        highest[minor] = max(highest.get(minor, -1), int(patch)) + 1
        result[version] = f"{minor}.{highest[minor]}"
    return result


def parse_upgradable(apt_output: str) -> tuple[str, ...]:
    """
    Return the packages ``apt list --upgradable`` reports, as ``name old → new``.

    :param apt_output: Output of ``apt list --upgradable``.
    """
    packages: list[str] = []
    for raw_line in apt_output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("Listing"):
            continue
        # a line in an unknown format still counts as an update
        if match := UPGRADABLE_PATTERN.fullmatch(line):
            packages.append(f"{match['name']} {match['old']} → {match['new']}")
        else:
            packages.append(line)
    return tuple(packages)


def pull_request_body(
    line: BaseImageLine, new_version: str, state: BaseImageState, branch: str
) -> str:
    """
    Return the body of the pull request that moves a branch to a rebuilt base image.

    :param line: The rebuilt base image line.
    :param new_version: Version of the rebuilt base image.
    :param state: How far the previous base image was behind.
    :param branch: Branch the pull request targets.
    """
    return (
        f"Moves `{branch}` from base image `{line.version}` to `{new_version}`, a rebuild "
        f"from `{line.branches[0]}` at {line.sha} with the newest Python and Debian updates.\n\n"
        f"{_update_list(state)}\n\n"
        "The tests of this pull request run on the new base image."
    )


def commit_message(line: BaseImageLine, new_version: str, state: BaseImageState) -> str:
    """
    Return the message of the commit that moves a pin to a rebuilt base image.

    :param line: The rebuilt base image line.
    :param new_version: Version of the rebuilt base image.
    :param state: How far the previous base image was behind.
    """
    return (
        f"⬆️ Update base image to {new_version}\n\n"
        f"Moves the base image from `{line.version}` to `{new_version}`, a rebuild from "
        f"`{line.branches[0]}` at {line.sha} with the newest Python and Debian updates.\n\n"
        f"{_update_list(state)}"
    )


def plan(
    lines: Iterable[BaseImageLine],
    states: Mapping[str, BaseImageState],
    tags: Iterable[str],
    backport: BackportBranch,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str | bool]]]:
    """
    Return the base images to build and the changes that move the pins to them.

    ``dev`` moves through a pull request, the next stable patch release through a commit on
    its backport branch.

    :param lines: The pinned base image lines.
    :param states: Per pinned version, how far it is behind.
    :param tags: Existing tags of the base image.
    :param backport: The backport branch of the next stable patch release.
    """
    stale = [line for line in lines if states[line.version].needs_rebuild]
    new_versions = next_versions((line.version for line in stale), tags)
    builds = [{"version": new_versions[line.version], "ref": line.sha} for line in stale]
    bumps: list[dict[str, str]] = []
    backports: list[dict[str, str | bool]] = []
    for line in stale:
        new_version = new_versions[line.version]
        state = states[line.version]
        for branch in line.branches:
            if branch == backport.source:
                backports.append(
                    {
                        "branch": backport.name,
                        "release": backport.version,
                        "exists": backport.exists,
                        "old": line.version,
                        "new": new_version,
                        "message": commit_message(line, new_version, state),
                    }
                )
            else:
                bumps.append(
                    {
                        "branch": branch,
                        "old": line.version,
                        "new": new_version,
                        "body": pull_request_body(line, new_version, state, branch),
                    }
                )
    return builds, bumps, backports


def main() -> int:
    """Run a base image refresh command."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--repository", type=Path, default=Path.cwd())
    plan_parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    try:
        backport = _backport_branch(args.repository)
        # a version both sides pin is built from the stable side, which ships it to most users
        branches = (backport.source, DEV_BRANCH)
        lines = group_lines({branch: _branch_pin(args.repository, branch) for branch in branches})
        states = {line.version: _inspect(line) for line in lines}
        builds, bumps, backports = plan(lines, states, _registry_tags(), backport)
    except RefreshError as err:
        print(f"::error::{err}", file=sys.stderr)
        return 1
    for line in lines:
        state = states[line.version]
        print(
            f"{line.version} ({', '.join(line.branches)}): Python {state.python_version}, "
            f"upstream {state.latest_python_version}, {len(state.upgradable)} package updates"
        )
    outputs = (
        f"builds={json.dumps(builds)}\nbumps={json.dumps(bumps)}\n"
        f"backports={json.dumps(backports)}\n"
    )
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as file_handle:
            file_handle.write(outputs)
    print(outputs, end="")
    return 0


def _backport_branch(repository: Path) -> BackportBranch:
    git = ("git", "-C", str(repository))
    # numbered like backport-to-stable.yml does, so both add to the same branch
    tags = _run(*git, "tag", "--merged", f"origin/{STABLE_BRANCH}", "--sort=-v:refname")
    version = next_stable_patch(tags.splitlines())
    remote_branch = f"refs/remotes/origin/{BACKPORT_BRANCH.format(version=version)}"
    return BackportBranch(version, exists=bool(_run(*git, "for-each-ref", remote_branch)))


def _branch_pin(repository: Path, branch: str) -> tuple[str, str, str]:
    sha = _run("git", "-C", str(repository), "rev-parse", f"origin/{branch}^{{commit}}")
    dockerfile = _run("git", "-C", str(repository), "show", f"{sha}:Dockerfile")
    python = _run("git", "-C", str(repository), "show", f"{sha}:.python-version")
    try:
        return sha, pinned_version(dockerfile), python
    except RefreshError as err:
        raise RefreshError(f"{branch}: {err}") from err


def _inspect(line: BaseImageLine) -> BaseImageState:
    image = f"{IMAGE}:{line.version}"
    apt_output = _run(
        "docker",
        "run",
        "--rm",
        "--pull=always",
        "--entrypoint=sh",
        image,
        "-c",
        "apt-get update -qq > /dev/null && apt list --upgradable 2> /dev/null",
    )
    return BaseImageState(
        python_version=_python_version(image),
        latest_python_version=_python_version(PYTHON_IMAGE.format(version=line.python), pull=True),
        upgradable=parse_upgradable(apt_output),
    )


def _python_version(image: str, pull: bool = False) -> str:
    if pull:
        _run("docker", "pull", "--quiet", image)
    env = json.loads(_run("docker", "image", "inspect", "--format={{json .Config.Env}}", image))
    for variable in env:
        name, _, value = variable.partition("=")
        if name == "PYTHON_VERSION":
            return str(value)
    raise RefreshError(f"{image} has no PYTHON_VERSION")


def _registry_tags() -> list[str]:
    token_url = f"https://ghcr.io/token?scope=repository:{REPOSITORY}:pull"
    with urllib.request.urlopen(token_url, timeout=TIMEOUT) as response:
        token = json.load(response)["token"]
    request = urllib.request.Request(
        f"https://ghcr.io/v2/{REPOSITORY}/tags/list?n=10000",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310 - fixed https URL
        return list(json.load(response)["tags"])


def _update_list(state: BaseImageState) -> str:
    python = (
        f"{state.python_version} → {state.latest_python_version}"
        if state.python_version != state.latest_python_version
        else f"{state.python_version} (unchanged)"
    )
    packages = (
        "\n".join(f"  - `{package}`" for package in state.upgradable)
        if state.upgradable
        else "  - none"
    )
    return f"- Python: {python}\n- Debian package updates:\n{packages}"


def _numeric_version(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def _run(*command: str) -> str:
    # stderr goes to the job log, so a failing command explains itself
    return subprocess.run(  # noqa: S603
        command, check=True, stdout=subprocess.PIPE, text=True
    ).stdout.strip()


if __name__ == "__main__":
    sys.exit(main())
