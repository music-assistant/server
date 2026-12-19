"""Tests for immutable-safe release workflow helpers."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
import zipfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from music_assistant.helpers.build_info import BUILD_INFO_FILE
from music_assistant.helpers.catalog import CATALOG_NEW_FILE, read_new_domains
from scripts.release_workflow import (
    APP_SECRETS_PATH,
    BETA_WEBSITE_URL,
    BLOG_FEED_TIMEOUT,
    OCI_REVISION_ANNOTATION,
    OCI_WHEEL_ANNOTATION,
    PROVIDERS_PATH,
    WEBSITE_URL,
    GitRepository,
    ReleaseSource,
    ReleaseWorkflowError,
    blog_post_url,
    channel_branch,
    compare_frontend_versions,
    compare_release_versions,
    determine_auto_release,
    fetch_blog_post_url,
    inspect_assets,
    is_current_release,
    main,
    new_providers,
    next_release_line,
    resolve_release_source,
    select_release,
    set_addon_version,
    stable_blog_post_url,
    update_addon_release,
    verify_app_secrets,
    verify_build_info,
    verify_oci_manifest,
)

ROOT = Path(__file__).parents[2]
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
SECRETS_BUNDLE = '{"salt": "c2FsdA==", "secrets": {"spotify_client_id": "dG9rZW4="}}'
DEPENDENCY_AUTO_MERGE_WORKFLOW = (
    ROOT / ".github" / "workflows" / "auto-merge-dependency-updates.yml"
)
PINNED_ACTION_FILES = (
    ROOT / ".github" / "workflows" / "release.yml",
    ROOT / ".github" / "workflows" / "auto-release.yml",
    ROOT / ".github" / "workflows" / "build-base-image.yml",
    ROOT / ".github" / "workflows" / "refresh-base-images.yml",
    ROOT / ".github" / "workflows" / "dev-image.yml",
    ROOT / ".github" / "workflows" / "dependabot-sync-manifests.yml",
    ROOT / ".github" / "workflows" / "pr-labels.yaml",
    ROOT / ".github" / "actions" / "generate-release-notes" / "action.yml",
)
LEGACY_AUTH_FILES = (
    *PINNED_ACTION_FILES,
    DEPENDENCY_AUTO_MERGE_WORKFLOW,
    ROOT / ".github" / "release-notes-config.yml",
)
FORBIDDEN_LEGACY_IDENTIFIERS = tuple(
    separator.join(parts)
    for separator, parts in (
        ("_", ("PRIVILEGED", "GITHUB", "TOKEN")),
        ("_", ("TRIAGE", "GITHUB", "TOKEN")),
        ("_", ("TRIAGE", "APP", "ID")),
        ("_", ("TRIAGE", "APP", "PRIVATE", "KEY")),
        ("-", ("music", "assistant", "machine")),
    )
)
# the workflow's steps use jq, which the runner has and the container of the tests lacks
needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")
# answers the reads of `gh api` with STUB_STABLE_SHA and logs every write, as GitHub would
STUB_GH = """#!/usr/bin/env python3
import json, os, sys
if "--method" in sys.argv:
    with open(os.environ["STUB_GH_LOG"], "a", encoding="utf-8") as log:
        log.write(" ".join(sys.argv[1:]) + "\\n")
    sha = next(arg.split("=", 1)[1] for arg in sys.argv if arg.startswith("sha="))
    print(json.dumps({"object": {"sha": sha}}))
else:
    print(os.environ["STUB_STABLE_SHA"])
"""
PULL_REQUEST_URL = "https://github.com/music-assistant/server/pull/"
BLOG_PATH = "/blog/2026/12/16/music-assistant-2-11/"
BLOG_URL = f"https://www.music-assistant.io{BLOG_PATH}"
BETA_BLOG_URL = f"https://beta.music-assistant.io{BLOG_PATH}"
POST_2_11 = f"<item><title>Music Assistant 2.11: Party time</title><link>{BLOG_URL}</link></item>\n"
# the feeds of both websites link their posts on the main website
BLOG_FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Music Assistant - News</title>
{POST_2_11}<item><title>Community Day 2026: Save the date!</title>
<link>https://www.music-assistant.io/blog/2026/08/13/community-day-2026-save-the-date/</link></item>
<item><title>Music Assistant 2.10: Turn up the fun</title>
<link>https://www.music-assistant.io/blog/2026/08/26/music-assistant-2-10/</link></item>
</channel></rss>
"""
RELEASE_NOTES = """## ⚠️ Important Notes

Back up before you update.

---

## 📦 Stable Release

_Changes since [2.10.16](https://github.com/music-assistant/server/releases/tag/2.10.16)_

### ⚠ Breaking Changes

- Retire the local audio provider (by @chrisuthe in #5965)

### 🚀 Features and enhancements

- Show a WiiM stereo pair as one player (by @marcelveldt in #7988)

### 🐛 Bugfixes

- Fix #1 crash after a restart (by @MarvinSchenkel in #9031)

### 🎨 Frontend Changes

- Add a Live sources page (by @marcelveldt in [#3295](https://github.com/music-assistant/frontend/pull/3295))

## :bow: Thanks to our contributors

@MarvinSchenkel, @chrisuthe, @marcelveldt
"""
IMPORTANT_NOTES = "## ⚠️ Important Notes\n\nBack up before you update.\n\n---"
BREAKING_CHANGES = (
    "### ⚠ Breaking Changes\n\n"
    f"- Retire the local audio provider (by @chrisuthe in [#5965]({PULL_REQUEST_URL}5965))"
)
BLOG_LINK = (
    f"Read all about this release in our [release blog]({BLOG_URL}), or see the [release notes]"
    "(https://github.com/music-assistant/server/releases/tag/2.11.0) for the full list of changes."
)


@pytest.fixture(name="repository")
def repository_fixture(tmp_path: Path) -> tuple[Path, GitRepository]:
    """Create a Git repository with one initial commit."""
    _git(tmp_path, "init", "-b", "dev")
    _git(tmp_path, "config", "user.name", "Release Test")
    _git(tmp_path, "config", "user.email", "release@example.com")
    _commit(tmp_path, "initial")
    return tmp_path, GitRepository(tmp_path)


def test_channel_branch_is_explicit() -> None:
    """Release channels map to their intended source branches."""
    assert channel_branch("stable") == "stable"
    assert channel_branch("rc") == "rc"
    assert channel_branch("beta") == "dev"
    assert channel_branch("nightly") == "dev"


@pytest.mark.parametrize(
    ("channel", "version", "branch"),
    [
        ("stable", "2.11.0", "rc"),
        ("stable", "2.10.17", "stable"),
        ("rc", "2.11.0rc2", "rc"),
        ("beta", "2.12.0b1", "dev"),
        ("nightly", "2.12.0.dev2026121004", "dev"),
    ],
)
def test_channel_branch_of_a_version(channel: str, version: str, branch: str) -> None:
    """A stable X.Y.0 ships from rc, every other release from its channel's branch."""
    assert channel_branch(channel, version) == branch


def test_channel_branch_rejects_a_version_of_another_channel() -> None:
    """The branch of a version is only resolved for a version of its channel."""
    with pytest.raises(ReleaseWorkflowError, match="invalid for the stable channel"):
        channel_branch("stable", "2.11.0rc1")


def test_nightly_uses_tag_commit_range_and_avoids_tag_collision(
    repository: tuple[Path, GitRepository],
) -> None:
    """Nightly discovery counts commits from tags and never reuses a failed tag."""
    path, git_repository = repository
    _git(path, "tag", "2.9.9")
    _git(path, "tag", "2.10.0.dev2026072501")
    _commit(path, "change one")
    _commit(path, "change two")

    decision = determine_auto_release(
        git_repository,
        "nightly",
        "HEAD",
        now=datetime(2026, 7, 25, 1, tzinfo=UTC),
    )

    assert decision.version == "2.10.0.dev2026072502"
    assert decision.previous_tag == "2.10.0.dev2026072501"
    assert decision.commits_since == 2
    assert decision.should_release is True


def test_nightly_requires_two_commits(repository: tuple[Path, GitRepository]) -> None:
    """A nightly is skipped when fewer than two commits follow its latest tag."""
    path, git_repository = repository
    _git(path, "tag", "2.9.9")
    _git(path, "tag", "2.10.0.dev2026072405")
    _commit(path, "only change")

    decision = determine_auto_release(
        git_repository,
        "nightly",
        "HEAD",
        now=datetime(2026, 7, 25, 5, tzinfo=UTC),
    )

    assert decision.commits_since == 1
    assert decision.should_release is False


@pytest.mark.parametrize(("channel", "tag"), [("beta", "2.10.0b1"), ("stable", "2.9.9")])
def test_auto_release_rejects_latest_tag_outside_source_history(
    repository: tuple[Path, GitRepository], channel: str, tag: str
) -> None:
    """A latest channel tag on another history cannot define a release range."""
    path, git_repository = repository
    source_sha = _git(path, "rev-parse", "HEAD")
    _git(path, "checkout", "--orphan", "unrelated")
    (path / "state").unlink()
    _commit(path, "unrelated")
    _git(path, "tag", tag)

    with pytest.raises(ReleaseWorkflowError, match="not an ancestor"):
        determine_auto_release(git_repository, channel, source_sha)


def test_stable_auto_release_increments_the_patch_of_its_line(
    repository: tuple[Path, GitRepository],
) -> None:
    """A stable auto-release counts the commits after the latest stable tag on its branch."""
    path, git_repository = repository
    _git(path, "tag", "2.9.9")
    _commit(path, "stable patch")

    decision = determine_auto_release(git_repository, "stable", "HEAD")

    assert decision.version == "2.9.10"
    assert decision.previous_tag == "2.9.9"
    assert decision.commits_since == 1
    assert decision.should_release is True


@pytest.mark.parametrize(("channel", "tag"), [("stable", "2.9.9"), ("beta", "2.10.0b1")])
def test_auto_release_skips_without_new_commits(
    repository: tuple[Path, GitRepository], channel: str, tag: str
) -> None:
    """No channel releases when nothing was committed since its latest tag."""
    path, git_repository = repository
    _git(path, "tag", tag)

    decision = determine_auto_release(git_repository, channel, "HEAD")

    assert decision.commits_since == 0
    assert decision.should_release is False


def test_stable_auto_release_continues_in_an_rc_window(
    repository: tuple[Path, GitRepository],
) -> None:
    """An RC of the next line does not hold back a patch release of the current line."""
    path, git_repository = repository
    _git(path, "tag", "2.9.9")
    _git(path, "checkout", "-b", "rc")
    _commit(path, "rc work")
    _git(path, "tag", "2.10.0rc2")
    _git(path, "checkout", "-b", "stable", "2.9.9")
    _commit(path, "backport")

    decision = determine_auto_release(git_repository, "stable", "HEAD")

    assert decision.version == "2.9.10"
    assert decision.previous_tag == "2.9.9"
    assert decision.should_release is True


def test_stable_auto_release_continues_after_rc_base_released(
    repository: tuple[Path, GitRepository],
) -> None:
    """Patch releases resume once the RC's base version has shipped as stable."""
    path, git_repository = repository
    _git(path, "tag", "2.10.0rc2")
    _commit(path, "release work")
    _git(path, "tag", "2.10.0")
    _commit(path, "patch work")

    decision = determine_auto_release(git_repository, "stable", "HEAD")

    assert decision.version == "2.10.1"
    assert decision.previous_tag == "2.10.0"


def test_rc_auto_release_continues_from_the_previous_rc(
    repository: tuple[Path, GitRepository],
) -> None:
    """The next RC of a version follows the previous RC of that version."""
    path, git_repository = repository
    _git(path, "tag", "2.9.9")
    _commit(path, "beta work")
    _git(path, "tag", "2.10.0b1")
    _commit(path, "rc work")
    _git(path, "tag", "2.10.0rc1")

    decision = determine_auto_release(git_repository, "rc", "HEAD")

    assert decision.version == "2.10.0rc2"


def test_current_release_combines_beta_and_rc_channels(
    repository: tuple[Path, GitRepository],
) -> None:
    """An older beta retry cannot move the shared beta channel behind an RC."""
    path, git_repository = repository
    _git(path, "tag", "2.10.0b8")
    _git(path, "tag", "2.10.0rc1")

    assert is_current_release(git_repository, "rc", "2.10.0rc1") == (
        True,
        "2.10.0rc1",
    )
    assert is_current_release(git_repository, "beta", "2.10.0b8") == (
        False,
        "2.10.0rc1",
    )


@pytest.mark.parametrize(
    ("tags", "stable_line", "rc_line", "dev_line"),
    [
        # a beta phase: dev heads for 2.11, stable patches 2.10
        (["2.10.0rc3", "2.10.0", "2.10.4", "2.11.0b9"], "2.10", "2.11", "2.11"),
        # an RC window: stable still patches 2.10 while rc carries 2.11
        (["2.10.4", "2.11.0b9", "2.11.0rc1"], "2.10", "2.11", "2.11"),
        # right after 2.11.0, before the first 2.12 beta: rc still names the line of its last RC
        (["2.10.4", "2.11.0b9", "2.11.0rc2", "2.11.0"], "2.11", "2.11", "2.12"),
        # the next beta starts the next RC line
        (["2.10.4", "2.11.0b9", "2.11.0rc2", "2.11.0", "2.12.0b1"], "2.11", "2.12", "2.12"),
    ],
)
def test_next_release_line_of_a_branch(
    tags: list[str], stable_line: str, rc_line: str, dev_line: str
) -> None:
    """A branch heads for the line of the next release auto-release cuts from it."""
    assert next_release_line("stable", tags) == stable_line
    assert next_release_line("rc", tags) == rc_line
    assert next_release_line("dev", tags) == dev_line


def test_stable_minor_release_ships_the_newest_rc(repository: tuple[Path, GitRepository]) -> None:
    """A stable X.Y.0 ships the commit of its newest RC, and stable moves there afterwards."""
    path, git_repository = repository
    commits = _release_lines(path)
    expected = ReleaseSource(commits["rc2"], stable_sha=commits["stable"])

    assert resolve_release_source(git_repository, "stable", "2.11.0") == expected
    assert (
        resolve_release_source(git_repository, "stable", "2.11.0", commits["rc2"].upper())
        == expected
    )


def test_stable_minor_release_refuses_a_commit_no_rc_tested(
    repository: tuple[Path, GitRepository],
) -> None:
    """A stable X.Y.0 cannot ship a later commit of rc."""
    path, git_repository = repository
    commits = _release_lines(path)

    with pytest.raises(ReleaseWorkflowError, match=r"2\.11\.0 ships 2\.11\.0rc2"):
        resolve_release_source(git_repository, "stable", "2.11.0", commits["rc"])


def test_stable_minor_release_needs_an_rc(repository: tuple[Path, GitRepository]) -> None:
    """A stable X.Y.0 without an RC of its version has nothing to ship."""
    path, git_repository = repository
    _release_lines(path)

    with pytest.raises(ReleaseWorkflowError, match=r"cut 2\.12\.0rc1 first"):
        resolve_release_source(git_repository, "stable", "2.12.0")


def test_stable_minor_release_refuses_unreleased_stable_commits(
    repository: tuple[Path, GitRepository],
) -> None:
    """Moving stable to X.Y.0 must not drop stable commits that no release shipped."""
    path, git_repository = repository
    _release_lines(path)
    _git(path, "checkout", "stable")
    _set_remote_branch(path, "stable", _commit(path, "unreleased backport"))

    with pytest.raises(ReleaseWorkflowError, match=r"1 commit\(s\) after 2\.10\.1"):
        resolve_release_source(git_repository, "stable", "2.11.0")


@pytest.mark.parametrize(
    "pins",
    [["1.7.4"], ["1.7.4", "1.7.5"], ["1.7.4", "latest"]],
    ids=["moved", "moved twice", "moved back"],
)
def test_stable_minor_release_drops_base_image_pin_moves(
    repository: tuple[Path, GitRepository], pins: list[str]
) -> None:
    """Moving stable to X.Y.0 may drop commits that only move the base image pin."""
    path, git_repository = repository
    _pin_base_image(path, "latest")
    commits = _release_lines(path)
    _git(path, "checkout", "stable")
    for pin in pins:
        _pin_base_image(path, pin)
    stable_sha = _git(path, "rev-parse", "HEAD")
    _set_remote_branch(path, "stable", stable_sha)

    assert resolve_release_source(git_repository, "stable", "2.11.0") == ReleaseSource(
        commits["rc2"], stable_sha=stable_sha
    )


@pytest.mark.parametrize("backport", ["another file", "another Dockerfile line"])
def test_stable_minor_release_refuses_a_backport_next_to_a_base_image_pin_move(
    repository: tuple[Path, GitRepository], backport: str
) -> None:
    """A base image pin move on stable does not let any other unreleased change be dropped."""
    path, git_repository = repository
    _pin_base_image(path, "latest")
    _release_lines(path)
    _git(path, "checkout", "stable")
    _pin_base_image(path, "1.7.4")
    if backport == "another file":
        _commit(path, "unreleased backport")
    else:
        _pin_base_image(path, "1.7.4", "RUN echo backport\n")
    _set_remote_branch(path, "stable", _git(path, "rev-parse", "HEAD"))

    with pytest.raises(ReleaseWorkflowError, match=r"2 commit\(s\) after 2\.10\.1"):
        resolve_release_source(git_repository, "stable", "2.11.0")


def test_stable_minor_release_rerun_leaves_stable_alone(
    repository: tuple[Path, GitRepository],
) -> None:
    """A rerun after stable moved to the release does not move stable again."""
    path, git_repository = repository
    commits = _release_lines(path)
    _git(path, "tag", "2.11.0", commits["rc2"])
    _set_remote_branch(path, "stable", commits["rc2"])

    assert resolve_release_source(git_repository, "stable", "2.11.0") == ReleaseSource(
        commits["rc2"], stable_sha=None
    )


def test_stable_patch_release_continues_from_the_previous_stable_release(
    repository: tuple[Path, GitRepository],
) -> None:
    """A stable patch ships the head of stable, which must hold the previous stable release."""
    path, git_repository = repository
    commits = _release_lines(path)

    assert resolve_release_source(git_repository, "stable", "2.10.2") == ReleaseSource(
        commits["stable"], stable_sha=None
    )

    _set_remote_branch(path, "stable", _git(path, "rev-parse", "2.10.0"))
    with pytest.raises(ReleaseWorkflowError, match=r"Previous 2\.10\.1 is not an ancestor"):
        resolve_release_source(git_repository, "stable", "2.10.2")


def test_rc_release_continues_from_the_previous_release(
    repository: tuple[Path, GitRepository],
) -> None:
    """An RC ships the head of rc, which must hold the release its notes start from."""
    path, git_repository = repository
    _git(path, "tag", "2.11.0b1")
    rc_sha = _commit(path, "fast-forwarded to dev")
    _set_remote_branch(path, "rc", rc_sha)

    assert resolve_release_source(git_repository, "rc", "2.11.0rc1") == ReleaseSource(
        rc_sha, stable_sha=None
    )

    # a beta released from dev after rc was fast-forwarded
    _commit(path, "after the fast-forward")
    _git(path, "tag", "2.11.0b2")
    with pytest.raises(ReleaseWorkflowError, match=r"Previous 2\.11\.0b2 is not an ancestor"):
        resolve_release_source(git_repository, "rc", "2.11.0rc1")


@pytest.mark.parametrize(
    ("channel", "version"), [("beta", "2.12.0b1"), ("nightly", "2.12.0.dev2026121004")]
)
def test_dev_release_ships_a_commit_of_dev(
    repository: tuple[Path, GitRepository], channel: str, version: str
) -> None:
    """A beta or nightly ships the head of dev, or a requested commit of dev."""
    path, git_repository = repository
    commits = _release_lines(path)
    _set_remote_branch(path, "dev", commits["rc"])

    assert resolve_release_source(git_repository, channel, version) == ReleaseSource(
        commits["rc"], stable_sha=None
    )
    assert resolve_release_source(git_repository, channel, version, commits["rc2"]) == (
        ReleaseSource(commits["rc2"], stable_sha=None)
    )
    with pytest.raises(ReleaseWorkflowError, match="is not part of dev"):
        resolve_release_source(git_repository, channel, version, commits["stable"])


@pytest.mark.parametrize("requested_sha", ["dev", "2.11.0rc2", "abc1234"])
def test_release_source_must_be_a_full_sha(
    repository: tuple[Path, GitRepository], requested_sha: str
) -> None:
    """A requested source is a full commit SHA, never a branch, a tag or a short SHA."""
    path, git_repository = repository
    _release_lines(path)
    _set_remote_branch(path, "dev", _git(path, "rev-parse", "HEAD"))

    with pytest.raises(ReleaseWorkflowError, match="full commit SHA"):
        resolve_release_source(git_repository, "beta", "2.12.0b1", requested_sha)


def test_resolve_source_writes_the_stable_promotion(
    repository: tuple[Path, GitRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    """resolve-source hands the release the source and the head of stable to move from."""
    path, _ = repository
    commits = _release_lines(path)
    output = path / "github_output"
    command = ["resolve-source", "--channel", "stable", "--version", "2.11.0"]
    # the release workflow passes an empty source_sha as an empty argument
    command += ["--requested-sha", "", "--repository", str(path), "--github-output", str(output)]
    monkeypatch.setattr("sys.argv", ["release_workflow.py", *command])

    assert main() == 0
    assert output.read_text(encoding="utf-8").splitlines() == [
        f"sha={commits['rc2']}",
        "promote_stable=true",
        f"stable_sha={commits['stable']}",
    ]


@pytest.mark.parametrize(
    "version",
    ["2.11.0.dev2026111503", "2.11.0b2", "2.11.0rc1", "2.11.0", "2.11.4"],
)
def test_new_providers_are_those_the_previous_release_line_lacks(
    repository: tuple[Path, GitRepository], version: str
) -> None:
    """A provider stays new for its whole release line, on every channel."""
    path, git_repository = repository
    _add_file(path, _manifest("universal_player"))
    _git(path, "tag", "2.10.0")
    _add_file(path, _manifest("backported"))
    _git(path, "tag", "2.10.1")
    # a provider that takes the place of a removed one is new as well
    _git(path, "rm", "--quiet", _manifest("universal_player"))
    _add_file(path, _manifest("yoto"))
    _git(path, "tag", "2.11.0")
    source_sha = _add_file(path, _manifest("fip"))
    _add_file(path, _manifest("after_the_release"))

    assert new_providers(git_repository, version, source_sha) == ["fip", "yoto"]


def test_new_providers_need_a_stable_release_of_an_earlier_line(
    repository: tuple[Path, GitRepository],
) -> None:
    """Without a stable release of an earlier line there is nothing to compare with."""
    path, git_repository = repository
    _git(path, "tag", "2.10.0b3")
    _git(path, "tag", "2.11.0")
    source_sha = _add_file(path, _manifest("fip"))

    assert new_providers(git_repository, "2.11.1", source_sha) == []


def test_new_providers_are_provider_folders_only(
    repository: tuple[Path, GitRepository],
) -> None:
    """Only the manifest of a provider folder counts, not a template or a file next to it."""
    path, git_repository = repository
    _add_file(path, _manifest("snapcast"))
    _git(path, "tag", "2.10.0")
    _add_file(path, _manifest("_demo_music_provider"))
    _add_file(path, f"{PROVIDERS_PATH}/snapcast/snapweb/manifest.json")
    _add_file(path, f"{PROVIDERS_PATH}/snapcast/icon.svg")
    source_sha = _add_file(path, _manifest("fip"))

    assert new_providers(git_repository, "2.11.0b1", source_sha) == ["fip"]


def test_new_providers_file_is_what_the_server_reads(
    repository: tuple[Path, GitRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release build writes the list in the form the server reads at start."""
    path, _ = repository
    _git(path, "tag", "2.10.0")
    source_sha = _add_file(path, _manifest("fip"))
    monkeypatch.chdir(path)
    command = f"new-providers --version 2.11.0b1 --source-sha {source_sha} --output new.json"
    monkeypatch.setattr("sys.argv", ["release_workflow.py", *command.split()])

    assert main() == 0
    assert read_new_domains(path / "new.json") == {"fip"}


@pytest.mark.parametrize(
    ("current", "requested", "relation"),
    [
        ("2.10.0.dev2026072502", "2.10.0.dev2026072501", "newer"),
        ("2.10.0b1", "2.10.0.dev2026072502", "newer"),
        ("2.10.0rc1", "2.10.0b20", "newer"),
        ("2.10.0", "2.10.0rc4", "newer"),
        ("2.9.10", "2.10.0", "older"),
        ("2.10.0b8", "2.10.0b8", "equal"),
    ],
)
def test_release_version_order(
    current: str,
    requested: str,
    relation: str,
) -> None:
    """Rolling aliases use release ordering across all supported stages."""
    assert compare_release_versions(current, requested) == relation


@pytest.mark.parametrize(
    ("current", "requested", "relation"),
    [
        ("2.17.235", "2.17.234", "newer"),
        ("2.17.186.post3", "2.17.186", "newer"),
        ("2.17.186", "2.17.186.post1", "older"),
        ("2.17.228", "2.17.228.0", "equal"),
    ],
)
def test_frontend_version_order(
    current: str,
    requested: str,
    relation: str,
) -> None:
    """Frontend dispatches compare numeric and post-release versions."""
    assert compare_frontend_versions(current, requested) == relation


def test_select_release_returns_none_without_an_exact_tag() -> None:
    """Release selection ignores nonmatching tags across every API page."""
    release_pages = [
        [{"id": 10, "tag_name": "2.10.0b7"}],
        [],
        [{"id": 11, "tag_name": "2.10.0B8"}],
    ]

    assert select_release(release_pages, "2.10.0b8") is None


def test_select_release_finds_one_exact_draft_across_pages() -> None:
    """Release selection returns the exact draft and its existing id."""
    expected = {
        "id": 359740600,
        "tag_name": "2.10.0b8",
        "draft": True,
        "immutable": False,
    }
    release_pages = [
        [{"id": 10, "tag_name": "2.10.0b7"}],
        [expected],
        [{"id": 12, "tag_name": "2.10.0b80"}],
    ]

    assert select_release(release_pages, "2.10.0b8") is expected


def test_select_release_rejects_duplicate_exact_tags() -> None:
    """Release selection fails closed when multiple releases use the exact tag."""
    release_pages = [
        [{"id": 359740600, "tag_name": "2.10.0b8"}],
        [{"id": 359752771, "tag_name": "2.10.0b8"}],
    ]

    with pytest.raises(
        ReleaseWorkflowError,
        match=re.escape("Multiple releases match exact tag 2.10.0b8: 359740600, 359752771"),
    ):
        select_release(release_pages, "2.10.0b8")


def test_release_assets_match_names_sizes_and_digests(tmp_path: Path) -> None:
    """Local distributions must exactly match GitHub's two release assets."""
    version = "2.10.0b8"
    assets_directory = tmp_path / "assets"
    assets_directory.mkdir()
    wheel = assets_directory / f"music_assistant-{version}-py3-none-any.whl"
    source = assets_directory / f"music_assistant-{version}.tar.gz"
    wheel.write_bytes(b"wheel")
    source.write_bytes(b"source")
    release_json = tmp_path / "release.json"
    release_json.write_text(
        json.dumps(
            {
                "assets": [
                    _api_asset(wheel),
                    _api_asset(source),
                ]
            }
        ),
        encoding="utf-8",
    )

    assets = inspect_assets(
        version,
        directory=assets_directory,
        release_json=release_json,
    )

    assert assets[0].sha256 == hashlib.sha256(b"wheel").hexdigest()
    assert assets[1].sha256 == hashlib.sha256(b"source").hexdigest()


def test_release_assets_reject_extras(tmp_path: Path) -> None:
    """A draft with any extra asset is not safe to publish."""
    version = "2.10.0b8"
    wheel = tmp_path / f"music_assistant-{version}-py3-none-any.whl"
    source = tmp_path / f"music_assistant-{version}.tar.gz"
    wheel.write_bytes(b"wheel")
    source.write_bytes(b"source")
    (tmp_path / "unexpected.txt").write_text("unexpected", encoding="utf-8")

    with pytest.raises(ReleaseWorkflowError, match="exactly"):
        inspect_assets(version, directory=tmp_path)


def test_release_assets_reject_duplicate_api_entries(tmp_path: Path) -> None:
    """Two API entries with the same expected name are not two exact assets."""
    version = "2.10.0b8"
    wheel = tmp_path / f"music_assistant-{version}-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    release_json = tmp_path / "release.json"
    release_json.write_text(
        json.dumps({"assets": [_api_asset(wheel), _api_asset(wheel)]}),
        encoding="utf-8",
    )

    with pytest.raises(ReleaseWorkflowError, match="duplicate"):
        inspect_assets(version, release_json=release_json)


@pytest.mark.parametrize(
    ("wheel_secrets", "sdist_secrets", "error"),
    [
        (SECRETS_BUNDLE, False, None),
        (None, False, "does not contain"),
        (SECRETS_BUNDLE, True, "must not contain"),
        # the JSON metadata envelope GitHub returns when it declines a raw download
        ('{"name": "app_secrets.json", "content": ""}', False, "not a secrets bundle"),
        ("", False, "not a secrets bundle"),
        ('{"salt": "", "secrets": {}}', False, "not a secrets bundle"),
    ],
)
def test_app_secrets_ship_in_the_wheel_only(
    tmp_path: Path, wheel_secrets: str | None, sdist_secrets: bool, error: str | None
) -> None:
    """The app secrets must reach the wheel (and the image), never the source distribution."""
    version = "2.10.0b8"
    _write_dists(tmp_path, version, wheel_secrets=wheel_secrets, sdist_secrets=sdist_secrets)

    if error is None:
        verify_app_secrets(version, tmp_path)
    else:
        with pytest.raises(ReleaseWorkflowError, match=error):
            verify_app_secrets(version, tmp_path)


def test_release_workflow_builds_the_source_distribution_without_app_secrets() -> None:
    """Only the wheel is built after the app secrets are provisioned, and both are verified."""
    workflow_text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    workflow = cast("dict[str, Any]", yaml.safe_load(workflow_text))
    step_names = [step.get("name") for step in workflow["jobs"]["build_artifacts"]["steps"]]

    assert (
        step_names.index("Build source distribution")
        < step_names.index("Provision app secrets")
        < step_names.index("Build wheel")
        < step_names.index("Verify bundled app secrets")
    )
    sdist_step = _workflow_step(workflow, "build_artifacts", "Build source distribution")
    assert sdist_step["run"] == "python3 -m build --sdist"
    wheel_step = _workflow_step(workflow, "build_artifacts", "Build wheel")
    assert wheel_step["run"] == "python3 -m build --wheel"
    # reused draft assets are verified too
    assert "if" not in _workflow_step(workflow, "build_artifacts", "Verify bundled app secrets")


def test_release_workflow_records_the_new_providers_before_it_builds() -> None:
    """The list of new providers is worked out from the release tags, for both distributions."""
    workflow_text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    workflow = cast("dict[str, Any]", yaml.safe_load(workflow_text))
    step_names = [step.get("name") for step in workflow["jobs"]["build_artifacts"]["steps"]]
    name = "Record the providers that are new in this release line"

    assert step_names.index(name) < step_names.index("Build source distribution")
    # the release tags only come with the full history
    checkout = _workflow_step(workflow, "build_artifacts", "Check out release source")
    assert checkout["with"]["fetch-depth"] == 0
    step = _workflow_step(workflow, "build_artifacts", name)
    # recorded whenever the distributions are built
    sdist_step = _workflow_step(workflow, "build_artifacts", "Build source distribution")
    assert step["if"] == sdist_step["if"]
    assert step["env"]["SOURCE_SHA"] == "${{ needs.resolve.outputs.source_sha }}"
    run = str(step["run"])
    assert "release_workflow.py new-providers" in run
    assert f"--output source/{CATALOG_NEW_FILE.relative_to(ROOT).as_posix()}" in run
    # a release without the file only marks nothing as new
    assert step["continue-on-error"] is True


def test_oci_manifest_requires_exact_platforms_and_provenance() -> None:
    """The exact image identifies its source and wheel on both target platforms."""
    source_sha = "a" * 40
    wheel_sha = "b" * 64
    manifest = {
        "digest": f"sha256:{'c' * 64}",
        "annotations": {
            OCI_REVISION_ANNOTATION: source_sha,
            OCI_WHEEL_ANNOTATION: wheel_sha,
        },
        "manifests": [
            {
                "digest": f"sha256:{'d' * 64}",
                "platform": {"os": "linux", "architecture": "amd64"},
            },
            {
                "digest": f"sha256:{'e' * 64}",
                "platform": {"os": "linux", "architecture": "arm64"},
            },
            {
                "digest": f"sha256:{'f' * 64}",
                "platform": {"os": "unknown", "architecture": "unknown"},
            },
        ],
    }

    digest, runtime_digests = verify_oci_manifest(manifest, source_sha, wheel_sha)

    assert digest == f"sha256:{'c' * 64}"
    assert runtime_digests == [f"sha256:{'d' * 64}", f"sha256:{'e' * 64}"]


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({}, None),
        (None, "unsupported installation"),
        ({"version": "2.10.0b7"}, "version"),
        # a build arg that no longer reaches the Dockerfile leaves an empty value behind
        ({"revision": ""}, "revision"),
        ({"wheel_sha256": None}, "wheel_sha256"),
    ],
)
def test_build_info_identifies_the_release(
    changes: dict[str, str | None] | None, error: str | None
) -> None:
    """The exact image must report the official build of this exact release."""
    version, source_sha, wheel_sha = "2.10.0b8", "a" * 40, "b" * 64
    release: dict[str, str | None] = {
        "version": version,
        "revision": source_sha,
        "wheel_sha256": wheel_sha,
    }
    build_info = None if changes is None else release | changes

    if error is None:
        verify_build_info(build_info, version, source_sha, wheel_sha)
    else:
        with pytest.raises(ReleaseWorkflowError, match=error):
            verify_build_info(build_info, version, source_sha, wheel_sha)


def test_release_workflow_verifies_the_build_info_of_the_exact_image() -> None:
    """The verified exact image must report an official build before anything is published."""
    workflow_text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    workflow = cast("dict[str, Any]", yaml.safe_load(workflow_text))
    step_names = [step.get("name") for step in workflow["jobs"]["exact_image"]["steps"]]

    assert step_names.index("Verify exact image") < step_names.index("Verify official build info")
    step = _workflow_step(workflow, "exact_image", "Verify official build info")
    # only skipped for a release source without the check, never for an existing image
    guarded_path = "music_assistant/helpers/build_info.py"
    assert step["if"] == f"hashFiles('source/{guarded_path}') != ''"
    assert (ROOT / guarded_path).is_file()
    assert step["env"]["DIGEST"] == "${{ steps.verify.outputs.digest }}"
    run = str(step["run"])
    assert '--entrypoint python "$IMAGE_REPOSITORY@$DIGEST"' in run
    assert "get_official_build_info" in run
    assert "release_workflow.py verify-build-info" in run
    assert "exact_image" in workflow["jobs"]["publish_release"]["needs"]


def test_release_image_build_args_reach_the_build_info_file() -> None:
    """The release passes the build info args to the Dockerfile, which writes the file it reads."""
    workflow_text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    workflow = cast("dict[str, Any]", yaml.safe_load(workflow_text))
    build_step = _workflow_step(workflow, "exact_image", "Build and push exact image")
    passed = set(re.findall(r"^(\w+)=", build_step["with"]["build-args"], re.MULTILINE))
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    # a build arg the Dockerfile does not declare is silently ignored; BuildKit reads BUILDKIT_* itself
    dockerfile_args = {name for name in passed if not name.startswith("BUILDKIT_")}
    assert dockerfile_args <= set(re.findall(r"^ARG (\w+)", dockerfile, re.MULTILINE))
    assert {"MASS_VERSION", "MASS_REVISION", "MASS_WHEEL_SHA256"} <= passed
    assert f"> {BUILD_INFO_FILE}" in dockerfile


def test_addon_update_replaces_duplicate_version_and_retains_three(tmp_path: Path) -> None:
    """Repeated downstream runs converge on one canonical three-release changelog."""
    config = tmp_path / "config.yaml"
    changelog = tmp_path / "CHANGELOG.md"
    config.write_text("name: Test\nversion: old\nstage: stable\n", encoding="utf-8")
    changelog.write_text(
        "# [new] - 01.01.2026\n\nold duplicate\n\n\n"
        "# [older] - 31.12.2025\n\nolder notes\n\n\n"
        "# [new] - 30.12.2025\n\nsecond duplicate\n\n\n"
        "# [older] - 30.12.2025\n\nolder duplicate\n\n\n"
        "# [oldest] - 29.12.2025\n\noldest notes\n",
        encoding="utf-8",
    )

    update_addon_release(
        config,
        changelog,
        version="new",
        release_date="02.01.2026",
        notes="canonical notes",
    )
    first_result = changelog.read_text(encoding="utf-8")
    update_addon_release(
        config,
        changelog,
        version="new",
        release_date="02.01.2026",
        notes="canonical notes",
    )

    assert config.read_text(encoding="utf-8").splitlines()[1] == "version: new"
    assert changelog.read_text(encoding="utf-8") == first_result
    assert first_result.count("# [new]") == 1
    assert first_result.count("# [older]") == 1
    assert "# [older]" in first_result
    assert "# [oldest]" in first_result


def test_addon_changelog_links_server_pull_requests(tmp_path: Path) -> None:
    """Home Assistant does not link a bare #1234, so the changelog links each server PR."""
    config, changelog = _addon_files(tmp_path)
    changelog.write_text(
        "# [2.10.16] - 01.12.2026\n\n- Fix the queue (by @a in #8800)\n", encoding="utf-8"
    )
    notes = (
        "- Fix #1 crash after a restart (by @b in #9031)\n"
        "- Fix the menu (by @c in [#2646](https://github.com/music-assistant/frontend/pull/2646))\n"
    )

    update_addon_release(
        config, changelog, version="2.11.1", release_date="17.12.2026", notes=notes
    )
    first_result = changelog.read_text(encoding="utf-8")
    update_addon_release(
        config, changelog, version="2.11.1", release_date="17.12.2026", notes=notes
    )

    assert changelog.read_text(encoding="utf-8") == first_result
    assert first_result == (
        "# [2.11.1] - 17.12.2026\n\n"
        f"- Fix #1 crash after a restart (by @b in [#9031]({PULL_REQUEST_URL}9031))\n"
        "- Fix the menu (by @c in [#2646](https://github.com/music-assistant/frontend/pull/2646))"
        "\n\n\n# [2.10.16] - 01.12.2026\n\n"
        f"- Fix the queue (by @a in [#8800]({PULL_REQUEST_URL}8800))\n"
    )


@pytest.mark.parametrize(
    ("notes", "blog_url", "expected"),
    [
        (RELEASE_NOTES, BLOG_URL, f"{IMPORTANT_NOTES}\n\n{BREAKING_CHANGES}\n\n{BLOG_LINK}"),
        (
            re.sub(r"### ⚠ Breaking Changes\n\n.*\n\n", "", RELEASE_NOTES),
            BLOG_URL,
            f"{IMPORTANT_NOTES}\n\n{BLOG_LINK}",
        ),
        (
            RELEASE_NOTES.replace(f"{IMPORTANT_NOTES}\n\n", ""),
            BLOG_URL,
            f"{BREAKING_CHANGES}\n\n{BLOG_LINK}",
        ),
        ("### 🐛 Bugfixes\n\n- Fix it (by @a in #1)\n", BLOG_URL, BLOG_LINK),
    ],
    ids=["both-sections", "important-notes", "breaking-changes", "no-sections"],
)
def test_addon_changelog_of_a_release_with_a_blog_post(
    tmp_path: Path, notes: str, blog_url: str, expected: str
) -> None:
    """With a blog post the entry keeps the important notes and breaking changes, then links it."""
    config, changelog = _addon_files(tmp_path)

    update_addon_release(
        config,
        changelog,
        version="2.11.0",
        release_date="16.12.2026",
        notes=notes,
        blog_url=blog_url,
    )

    assert changelog.read_text(encoding="utf-8") == f"# [2.11.0] - 16.12.2026\n\n{expected}\n"


def test_addon_changelog_without_a_blog_post_keeps_the_full_notes(tmp_path: Path) -> None:
    """Without a blog post the entry holds the full release notes, with linked pull requests."""
    config, changelog = _addon_files(tmp_path)

    update_addon_release(
        config, changelog, version="2.11.0", release_date="16.12.2026", notes=RELEASE_NOTES
    )

    expected = RELEASE_NOTES.strip()
    for number in ("5965", "7988", "9031"):
        expected = expected.replace(f"#{number})", f"[#{number}]({PULL_REQUEST_URL}{number}))")
    assert changelog.read_text(encoding="utf-8") == f"# [2.11.0] - 16.12.2026\n\n{expected}\n"


@pytest.mark.parametrize(
    ("channel", "version", "blog_url", "summary"),
    [
        ("stable", "2.11.0", BLOG_URL, True),
        ("stable", "2.11.0", None, False),
        ("stable", "2.11.1", BLOG_URL, False),
        ("beta", "2.12.0b1", BLOG_URL, False),
        ("rc", "2.11.0rc1", BLOG_URL, False),
        ("nightly", "2.12.0.dev2026121703", BLOG_URL, False),
    ],
    ids=["stable-minor", "stable-minor-without-blog", "stable-patch", "beta", "rc", "nightly"],
)
def test_update_addon_links_the_blog_of_a_stable_minor_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    channel: str,
    version: str,
    blog_url: str | None,
    summary: bool,
) -> None:
    """Only a stable X.Y.0 looks up its blog post, and the full notes stay without one."""
    config, changelog = _addon_files(tmp_path)
    notes = tmp_path / "notes.md"
    notes.write_text(RELEASE_NOTES, encoding="utf-8")
    lookups: list[str] = []

    def lookup(line: str) -> str | None:
        lookups.append(line)
        return blog_url

    monkeypatch.setattr("scripts.release_workflow.stable_blog_post_url", lookup)
    command = ["update-addon", "--config", str(config), "--changelog", str(changelog)]
    command += ["--channel", channel, "--version", version, "--release-date", "16.12.2026"]
    command += ["--notes", str(notes)]
    monkeypatch.setattr("sys.argv", ["release_workflow.py", *command])

    assert main() == 0

    assert lookups == (["2.11"] if version == "2.11.0" else [])
    result = changelog.read_text(encoding="utf-8")
    assert ("Read all about this release in our [release blog]" in result) is summary
    assert ("### 🐛 Bugfixes" in result) is not summary


def test_release_workflow_tells_the_addon_update_its_channel() -> None:
    """The add-on update needs the channel to know whether the release has a blog post."""
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    step = _workflow_step(workflow, "update_addon", "Update add-on release")

    assert step["env"]["CHANNEL"] == "${{ inputs.channel }}"
    assert '--channel "$CHANNEL"' in step["run"]


@pytest.mark.parametrize(
    ("feed", "line", "website", "expected"),
    [
        (BLOG_FEED, "2.11", WEBSITE_URL, BLOG_URL),
        (BLOG_FEED, "2.11", BETA_WEBSITE_URL, BETA_BLOG_URL),
        (
            BLOG_FEED,
            "2.10",
            WEBSITE_URL,
            "https://www.music-assistant.io/blog/2026/08/26/music-assistant-2-10/",
        ),
        # matched by title when the link has another slug
        (
            BLOG_FEED.replace("music-assistant-2-11/", "party-time/"),
            "2.11",
            WEBSITE_URL,
            "https://www.music-assistant.io/blog/2026/12/16/party-time/",
        ),
        # 2.1 never matches the 2.10 post
        (BLOG_FEED, "2.1", WEBSITE_URL, None),
        (BLOG_FEED, "2.12", WEBSITE_URL, None),
    ],
)
def test_blog_post_url(feed: str, line: str, website: str, expected: str | None) -> None:
    """The blog post of a release line is found by its link or title, on the given website."""
    assert blog_post_url(feed, line, website) == expected


def test_blog_feed_is_read_with_a_user_agent_the_website_accepts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The website refuses Python's default user agent, so the feed request names ours."""
    sent: list[urllib.request.Request] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        assert timeout == BLOG_FEED_TIMEOUT
        sent.append(request)
        return io.BytesIO(BLOG_FEED.encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    assert fetch_blog_post_url("2.11", WEBSITE_URL) == BLOG_URL
    assert [request.full_url for request in sent] == [f"{WEBSITE_URL}/blog/rss.xml"]
    assert sent[0].get_header("User-agent", "").startswith("MusicAssistantRelease ")


@pytest.mark.parametrize(
    ("feeds", "expected"),
    [
        ({WEBSITE_URL: BLOG_FEED, BETA_WEBSITE_URL: BLOG_FEED}, BLOG_URL),
        (
            {WEBSITE_URL: BLOG_FEED.replace(POST_2_11, ""), BETA_WEBSITE_URL: BLOG_FEED},
            BETA_BLOG_URL,
        ),
        ({BETA_WEBSITE_URL: BLOG_FEED}, BETA_BLOG_URL),
        ({}, None),
    ],
    ids=["website", "website-without-post", "website-unreachable", "none"],
)
def test_stable_blog_post_url_uses_the_beta_website_until_the_website_has_it(
    monkeypatch: pytest.MonkeyPatch, feeds: dict[str, str], expected: str | None
) -> None:
    """A stable release line links the website's post, or the beta website's until then."""

    def urlopen(request: urllib.request.Request, **_kwargs: object) -> io.BytesIO:
        website = request.full_url.removesuffix("/blog/rss.xml")
        if website not in feeds:
            raise urllib.error.URLError("unreachable")
        return io.BytesIO(feeds[website].encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    assert stable_blog_post_url("2.11") == expected


def test_addon_version_update_leaves_the_rest_of_the_config_alone(tmp_path: Path) -> None:
    """The dev add-on follows the nightly version without gaining a changelog."""
    config = tmp_path / "config.yaml"
    original = (
        "name: Music Assistant DEV SERVER\n"
        "# the nightly the development image sits on; bumped once that image is published\n"
        "version: 1.6.0\n"
        "slug: music_assistant_dev\n"
    )
    config.write_text(original, encoding="utf-8")

    set_addon_version(config, "2.10.0.dev2026081303")

    assert config.read_text(encoding="utf-8") == original.replace(
        "version: 1.6.0", "version: 2.10.0.dev2026081303"
    )
    assert list(tmp_path.iterdir()) == [config]


@pytest.mark.parametrize(
    "config_text",
    [
        "name: Music Assistant DEV SERVER\n",
        "name: Music Assistant DEV SERVER\nversion: 1.6.0\nslug: dev\nversion: 1.5.2\n",
    ],
    ids=["missing", "duplicate"],
)
def test_addon_version_update_requires_exactly_one_version_field(
    tmp_path: Path,
    config_text: str,
) -> None:
    """A missing or duplicated version field fails instead of writing a stale config."""
    config = tmp_path / "config.yaml"
    config.write_text(config_text, encoding="utf-8")

    with pytest.raises(ReleaseWorkflowError):
        set_addon_version(config, "2.10.0.dev2026081303")

    assert config.read_text(encoding="utf-8") == config_text


def test_release_workflow_leaves_the_dev_addon_alone() -> None:
    """The dev add-on follows the development image, which a release run does not publish."""
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    assert "music_assistant_dev" not in workflow
    assert "set-addon-version" not in workflow


def test_automation_drops_legacy_credentials() -> None:
    """Ensure migrated automation does not reference retired bot credentials."""
    for automation_path in LEGACY_AUTH_FILES:
        automation = automation_path.read_text(encoding="utf-8")
        for forbidden in FORBIDDEN_LEGACY_IDENTIFIERS:
            assert forbidden not in automation


def test_automation_pins_external_actions() -> None:
    """Ensure migrated automation pins external actions to immutable commits."""
    action_pattern = re.compile(
        r"^\s*(?:-\s+)?uses:\s+([^./][^@]+)@(\S+)(?:\s+#\s+(.+))?$",
        re.MULTILINE,
    )
    for workflow_path in PINNED_ACTION_FILES:
        workflow = workflow_path.read_text(encoding="utf-8")
        matches = action_pattern.findall(workflow)
        assert matches
        for _action, ref, comment in matches:
            assert re.fullmatch(r"[0-9a-f]{40}", ref)
            assert re.fullmatch(r"v\d+(?:\.\d+){0,2}", comment)


@pytest.mark.parametrize(
    ("login", "user_type", "user_id", "head_repository", "trusted"),
    [
        (
            "musicassistant-bot[bot]",
            "Bot",
            "304008617",
            "music-assistant/server",
            True,
        ),
        ("musicassistant-bot", "Bot", "304008617", "music-assistant/server", False),
        (
            "musicassistant-bot[bot]",
            "User",
            "304008617",
            "music-assistant/server",
            False,
        ),
        ("marcelveldt", "User", "6389780", "music-assistant/server", False),
        (
            "musicassistant-bot[bot]",
            "Bot",
            "304008617",
            "untrusted/server",
            False,
        ),
        (
            "musicassistant-bot[bot]",
            "Bot",
            "123456789",
            "music-assistant/server",
            False,
        ),
    ],
)
def test_dependency_auto_merge_app_bot_identity_contract(
    login: str,
    user_type: str,
    user_id: str,
    head_repository: str,
    trusted: bool,
) -> None:
    """Accept only the expected same-repository GitHub App bot identity."""
    workflow = yaml.safe_load(DEPENDENCY_AUTO_MERGE_WORKFLOW.read_text(encoding="utf-8"))
    expected = workflow["env"]

    is_trusted_app = (
        login == expected["EXPECTED_APP_BOT_LOGIN"]
        and user_type == "Bot"
        and user_id == expected["EXPECTED_APP_BOT_ID"]
        and head_repository == "music-assistant/server"
    )

    assert is_trusted_app is trusted


@pytest.mark.parametrize(
    ("login", "user_type", "user_id", "trusted"),
    [
        ("musicassistant-bot[bot]", "Bot", "304008617", True),
        ("marcelveldt", "User", "6389780", False),
        ("musicassistant-bot", "Bot", "304008617", False),
        ("musicassistant-bot[bot]", "User", "304008617", False),
        ("musicassistant-bot[bot]", "Bot", "123456789", False),
    ],
)
def test_dependency_auto_merge_commit_author_contract(
    login: str,
    user_type: str,
    user_id: str,
    trusted: bool,
) -> None:
    """Accept commits only from the expected GitHub App bot identity."""
    workflow = yaml.safe_load(DEPENDENCY_AUTO_MERGE_WORKFLOW.read_text(encoding="utf-8"))
    expected = workflow["env"]

    is_trusted_author = (
        login == expected["EXPECTED_APP_BOT_LOGIN"]
        and user_type == "Bot"
        and user_id == expected["EXPECTED_APP_BOT_ID"]
    )

    assert is_trusted_author is trusted


_FRONTEND_WHEEL = (
    "music-assistant-frontend @ https://github.com/music-assistant/frontend/releases/download/"
    "2.17.361/music_assistant_frontend-2.17.361-py3-none-any.whl#sha256=" + "a" * 64
)


@pytest.mark.parametrize(
    ("line", "allowed"),
    [
        (f'+  "{_FRONTEND_WHEEL}",', True),
        (f"-{_FRONTEND_WHEEL}", True),
        ('+  "music-assistant-models==1.1.237",', True),
        ("-music-assistant-models==1.1.236", True),
        ("+music-assistant-frontend==2.17.361", False),
        (f"+{_FRONTEND_WHEEL.replace('github.com', 'example.com')}", False),
        (f"+{_FRONTEND_WHEEL.removesuffix('a')}", False),
        (f"+{_FRONTEND_WHEEL.split('#', maxsplit=1)[0]}", False),
        (f"+{_FRONTEND_WHEEL}; python_version >= '3.14'", False),
        ("+music-assistant-models @ https://github.com/music-assistant/models/x.whl", False),
    ],
)
def test_dependency_auto_merge_pin_line(line: str, allowed: bool) -> None:
    """Allow only a models version pin or a frontend release wheel pinned by sha256."""
    workflow = yaml.safe_load(DEPENDENCY_AUTO_MERGE_WORKFLOW.read_text(encoding="utf-8"))
    result = subprocess.run(  # noqa: S603
        ["grep", "-qE", workflow["env"]["PIN_LINE"]],  # noqa: S607
        input=line,
        text=True,
        check=False,
    )

    assert (result.returncode == 0) is allowed


def test_dependency_auto_merge_verifies_each_package_at_its_source() -> None:
    """Check the models pin on PyPI and the frontend pin against its release asset digest."""
    workflow = yaml.safe_load(DEPENDENCY_AUTO_MERGE_WORKFLOW.read_text(encoding="utf-8"))
    steps = {step["name"]: step for step in workflow["jobs"]["auto-merge"]["steps"]}

    pypi_step = steps["Wait for package availability on PyPI"]
    assert pypi_step["if"] == "steps.package.outputs.package == 'music-assistant-models'"
    asset_step = steps["Verify frontend release asset"]
    assert asset_step["if"] == "steps.package.outputs.package == 'music-assistant-frontend'"
    assert ".immutable // false" in asset_step["run"]
    assert '"sha256:$SHA256"' in asset_step["run"]


def test_dependency_auto_merge_enforces_app_bot_identity_contract() -> None:
    """Ensure the workflow enforces the tested App bot identity contract."""
    workflow_text = DEPENDENCY_AUTO_MERGE_WORKFLOW.read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    assert workflow_text.count("musicassistant-bot[bot]") == 1
    assert {name: value for name, value in workflow["env"].items() if name != "PIN_LINE"} == {
        "EXPECTED_APP_BOT_LOGIN": "musicassistant-bot[bot]",
        "EXPECTED_APP_BOT_LOGIN_ENCODED": "musicassistant-bot%5Bbot%5D",
        "EXPECTED_APP_BOT_ID": "304008617",
        "EXPECTED_APP_SLUG": "musicassistant-bot",
        "EXPECTED_APP_INSTALLATION_ID": "146062122",
    }

    job = workflow["jobs"]["auto-merge"]
    steps = {step["name"]: step for step in job["steps"]}
    source_step = steps["Verify PR is from trusted source"]
    assert source_step["env"] == {
        "GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
        "BASE_REPOSITORY": "${{ github.repository }}",
        "HEAD_REPOSITORY": "${{ github.event.pull_request.head.repo.full_name }}",
        "PR_AUTHOR": "${{ github.event.pull_request.user.login }}",
        "PR_AUTHOR_ID": "${{ github.event.pull_request.user.id }}",
        "PR_AUTHOR_TYPE": "${{ github.event.pull_request.user.type }}",
    }
    source_check = source_step["run"]
    for required_check in (
        'if [ "$PR_AUTHOR" != "$EXPECTED_APP_BOT_LOGIN" ] ||',
        '[ "$PR_AUTHOR_TYPE" != "Bot" ] ||',
        '[ "$PR_AUTHOR_ID" != "$EXPECTED_APP_BOT_ID" ] ||',
        '[ "$HEAD_REPOSITORY" != "$BASE_REPOSITORY" ]; then',
        'gh api "/users/$EXPECTED_APP_BOT_LOGIN_ENCODED"',
    ):
        assert required_check in source_check
    assert "collaborators/" not in source_check

    author_check = steps["Verify commit authors"]["run"]
    assert '--arg login "$EXPECTED_APP_BOT_LOGIN"' in author_check
    assert '--argjson id "$EXPECTED_APP_BOT_ID"' in author_check
    assert ".author.login != $login" in author_check
    assert 'author.type != "Bot"' in author_check
    assert ".author.id != $id" in author_check
    assert "UNTRUSTED_AUTHORS" in author_check
    assert "UNATTRIBUTED" in author_check
    assert "COMMIT_COUNT" in author_check
    assert "collaborators/" not in author_check

    assert "auto-update-frontend-" in job["if"]
    assert "auto-update-models-" in job["if"]
    labels_check = steps["Verify PR labels and source"]["run"]
    assert '"dependencies"' in labels_check
    assert "auto-update-frontend-*" in labels_check
    assert "auto-update-models-*" in labels_check
    files_check = steps["Verify only dependency files were changed"]["run"]
    assert '"pyproject.toml"' in files_check
    assert '"requirements_all.txt"' in files_check
    diff_check = steps["Verify changes are version bumps"]["run"]
    assert "UNEXPECTED=" in diff_check
    assert "No added version pin found" in diff_check
    availability_check = steps["Wait for package availability on PyPI"]["run"]
    assert "python3 -m pip download --no-deps" in availability_check
    assert "--ignore-requires-python" in availability_check
    assert "--approve" in steps["Auto-approve PR"]["run"]
    enqueue = steps["Add to merge queue"]["run"]
    assert "--auto" in enqueue
    assert "--squash" not in enqueue

    discover = workflow["jobs"]["discover-stale"]["steps"][0]["run"]
    assert "--json mergeable" in discover
    assert '[ "$MERGEABLE" != "UNKNOWN" ] && break' in discover
    assert 'if [ "$MERGEABLE" != "CONFLICTING" ]; then' in discover
    assert "behind_by" not in discover

    refresh_steps = {step["name"]: step for step in workflow["jobs"]["refresh-stale"]["steps"]}
    identity_check = refresh_steps["Verify GitHub App identity"]["run"]
    assert '[ "$APP_SLUG" != "$EXPECTED_APP_SLUG" ] ||' in identity_check
    assert '[ "$INSTALLATION_ID" != "$EXPECTED_APP_INSTALLATION_ID" ]; then' in identity_check


def test_release_workflow_uses_minimum_preflight_permissions_and_expected_app() -> None:
    """Resolve can discover drafts while preflight and App tokens stay minimal."""
    workflow_path = ROOT / ".github" / "workflows" / "release.yml"
    workflow = workflow_path.read_text(encoding="utf-8")
    jobs = yaml.safe_load(workflow)["jobs"]

    assert jobs["resolve"]["permissions"] == {"contents": "write"}
    assert jobs["preflight"]["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
    }
    assert jobs["build_artifacts"]["permissions"] == {"contents": "write"}
    assert workflow.count("actions/create-github-app-token@") == 8
    assert workflow.count("outputs.installation-id") == 8
    assert 'EXPECTED_APP_INSTALLATION_ID: "146062122"' in workflow
    assert set(re.findall(r"secrets\.([A-Z0-9_]+)", workflow)) == {
        "ANTHROPIC_API_KEY",
        "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL",
        "DISCORD_BETA_WEBHOOK_URL",
        "MUSIC_ASSISTANT_BOT_PRIVATE_KEY",
    }
    assert set(re.findall(r"vars\.([A-Z0-9_]+)", workflow)) == {
        "DISCORD_BETA_TESTERS_ROLE_ID",
        "MUSIC_ASSISTANT_BOT_CLIENT_ID",
    }
    assert "ref: main" not in workflow
    assert "HEAD:main" not in workflow
    assert "compare-release-versions" in workflow
    assert "compare-frontend-versions" in workflow
    assert "idempotency_key" in workflow
    assert "repos/music-assistant/home-assistant-addon" in workflow
    assert "'.default_branch'" in workflow


@pytest.mark.parametrize(
    ("workflow_name", "guarded_job"),
    [("release.yml", "resolve"), ("auto-release.yml", "resolve-release")],
)
def test_release_workflows_require_dispatch_from_dev(workflow_name: str, guarded_job: str) -> None:
    """Release workflows fail before any other step or job unless they run from dev."""
    workflow = cast(
        "dict[str, Any]",
        yaml.safe_load(
            (ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
        ),
    )
    jobs = workflow["jobs"]
    guard = jobs[guarded_job]["steps"][0]

    assert guard["name"] == "Require dispatch from dev"
    assert guard["env"] == {"DISPATCH_REF": "${{ github.ref }}"}
    assert 'if [ "$DISPATCH_REF" != "refs/heads/dev" ]; then' in guard["run"]
    assert "exit 1" in guard["run"]
    for job_name, job in jobs.items():
        if job_name != guarded_job:
            needs = job["needs"]
            assert guarded_job in ([needs] if isinstance(needs, str) else needs), job_name


def test_release_workflow_dispatch_source_sha_is_optional_for_recovery() -> None:
    """Direct recovery keeps source_sha optional while workflow_call stays required."""
    workflow = cast(
        "Mapping[object, Any]",
        yaml.safe_load(
            (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        ),
    )
    triggers = _workflow_triggers(workflow)

    assert triggers["workflow_dispatch"]["inputs"]["source_sha"] == {
        "description": (
            "Exact full commit SHA for draft/published recovery; leave empty to "
            "resolve the current channel branch head (for a stable X.Y.0: its newest RC)"
        ),
        "required": False,
        "type": "string",
    }
    assert triggers["workflow_call"]["inputs"]["source_sha"] == {
        "description": "Exact source commit to release",
        "required": True,
        "type": "string",
    }


def test_release_workflow_resolves_the_exact_source_of_its_version() -> None:
    """Resolve picks the branch and the exact source of the version, with the stable promotion."""
    workflow = cast("dict[str, Any]", yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8")))
    branch_step = _workflow_step(workflow, "resolve", "Resolve source branch")
    source_step = _workflow_step(workflow, "resolve", "Resolve exact source commit")

    assert branch_step["env"]["VERSION"] == "${{ inputs.version }}"
    assert '--version "$VERSION"' in branch_step["run"]
    assert source_step["env"] == {
        "CHANNEL": "${{ inputs.channel }}",
        "REQUESTED_SHA": "${{ inputs.source_sha }}",
        "VERSION": "${{ inputs.version }}",
    }
    assert "release_workflow.py resolve-source" in source_step["run"]
    assert '--requested-sha "$REQUESTED_SHA"' in source_step["run"]
    assert "--repository source" in source_step["run"]
    outputs = workflow["jobs"]["resolve"]["outputs"]
    assert outputs["source_sha"] == "${{ steps.source.outputs.sha }}"
    assert outputs["promote_stable"] == "${{ steps.source.outputs.promote_stable }}"
    assert outputs["stable_sha"] == "${{ steps.source.outputs.stable_sha }}"


@pytest.mark.parametrize(
    ("channel", "version"),
    [
        ("stable", "2.10.17"),
        ("rc", "2.11.0rc2"),
        ("beta", "2.12.0b1"),
        ("nightly", "2.12.0.dev2026121004"),
    ],
)
def test_release_publishes_all_but_stable_as_prerelease(
    tmp_path: Path, channel: str, version: str
) -> None:
    """Every release except a stable one is published as a prerelease."""
    returncode, outputs, log = _run_release_step(
        tmp_path, "resolve", "Validate version", {"CHANNEL": channel, "VERSION": version}
    )

    assert returncode == 0, log
    assert outputs == {"is_prerelease": str(channel != "stable").lower()}


def test_release_tests_and_builds_on_the_base_image_of_its_source() -> None:
    """The release tests and builds its exact source on the base image its Dockerfile pins."""
    workflow = cast("dict[str, Any]", yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8")))
    checkout_step = _workflow_step(workflow, "exact_image", "Check out release source")
    build_step = _workflow_step(workflow, "exact_image", "Build and push exact image")

    assert workflow["jobs"]["preflight"]["with"] == {
        "ref": "${{ needs.resolve.outputs.source_sha }}"
    }
    assert checkout_step["with"]["ref"] == "${{ needs.resolve.outputs.source_sha }}"
    assert build_step["with"]["file"] == "source/Dockerfile"
    assert "BASE_IMAGE_VERSION" not in build_step["with"]["build-args"]


@pytest.mark.parametrize(
    ("base_image_arg", "version"),
    [
        ("ARG BASE_IMAGE_VERSION=1.2.3", "1.2.3"),
        ("ARG BASE_IMAGE_VERSION=latest", None),
        ("", None),
    ],
)
def test_tests_run_on_the_base_image_the_dockerfile_pins(
    tmp_path: Path, base_image_arg: str, version: str | None
) -> None:
    """The test workflow runs in the base image version the Dockerfile pins, and needs one."""
    (tmp_path / "Dockerfile").write_text(
        f"{base_image_arg}\nFROM ghcr.io/music-assistant/base:$BASE_IMAGE_VERSION\n",
        encoding="utf-8",
    )

    returncode, outputs, log = _run_test_container_step(tmp_path)

    if version is None:
        assert returncode == 1, log
        assert "::error::Dockerfile must pin ARG BASE_IMAGE_VERSION" in log
        assert "base_image_version" not in outputs
    else:
        assert returncode == 0, log
        assert outputs == {"base_image_version": version, "shards": "[1,2,3]"}


def test_dockerfile_pins_the_base_image_its_tests_run_on(tmp_path: Path) -> None:
    """The repository's Dockerfile pins a base image version the test workflow accepts."""
    shutil.copy(ROOT / "Dockerfile", tmp_path / "Dockerfile")

    returncode, outputs, log = _run_test_container_step(tmp_path)

    assert returncode == 0, log
    assert re.fullmatch(r"\d+\.\d+\.\d+", outputs["base_image_version"])


def test_release_workflow_moves_stable_after_the_release() -> None:
    """Only a published stable X.Y.0 moves stable, with a token of the expected App."""
    jobs = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    job = jobs["promote_stable"]

    assert job["needs"] == ["resolve", "publish_release"]
    assert job["if"] == "needs.resolve.outputs.promote_stable == 'true'"
    assert job["permissions"] == {}
    token, identity, move = job["steps"]
    assert token["with"]["repositories"] == "${{ github.repository }}"
    assert token["with"]["permission-contents"] == "write"
    assert '[ "$APP_SLUG" != "$EXPECTED_APP_SLUG" ]' in identity["run"]
    assert move["env"]["GH_TOKEN"] == "${{ steps.stable_token.outputs.token }}"


@pytest.mark.parametrize(
    ("current", "returncode", "moved"),
    [
        pytest.param("resolved", 0, True, marks=needs_jq),
        ("source", 0, False),
        ("other", 1, False),
    ],
)
def test_release_workflow_moves_stable_only_from_the_head_it_resolved(
    tmp_path: Path, current: str, returncode: int, moved: bool
) -> None:
    """Stable moves from the head resolve saw; a rerun passes, and a moved stable stops it."""
    shas = {"source": "a" * 40, "resolved": "b" * 40, "other": "c" * 40}
    result, _, log = _run_release_step(
        tmp_path,
        "promote_stable",
        "Move stable",
        {
            "SOURCE_SHA": shas["source"],
            "STABLE_SHA": shas["resolved"],
            "STUB_STABLE_SHA": shas[current],
            "VERSION": "2.11.0",
        },
    )

    assert result == returncode, log
    writes = (tmp_path / "gh.log").read_text(encoding="utf-8").splitlines()
    assert writes == (
        [
            "api --method PATCH repos/music-assistant/server/git/refs/heads/stable "
            f"-f sha={shas['source']} -F force=true"
        ]
        if moved
        else []
    )


def test_release_workflow_discovers_exact_drafts_from_paginated_releases() -> None:
    """Resolve discovers draft releases through the paginated releases endpoint."""
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    resolve_run = _workflow_step_run(
        workflow,
        job_name="resolve",
        step_name="Inspect existing tag and release",
    )

    assert "gh api --paginate --slurp" in resolve_run
    assert '"repos/$GITHUB_REPOSITORY/releases?per_page=100"' in resolve_run
    assert "release_workflow.py select-release" in resolve_run
    assert '--release-json "$release_json"' in resolve_run
    assert "release_id=$(sed -n 's/^release_id=//p' \"$release_lookup\")" in resolve_run


def test_release_workflow_reuses_resolved_draft_id() -> None:
    """Draft recovery and updates revalidate and reuse the resolved release id."""
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    parsed_workflow = cast("dict[str, Any]", yaml.safe_load(workflow))
    recover_step = _workflow_step(
        parsed_workflow,
        "build_artifacts",
        "Recover matching draft assets",
    )
    assert recover_step["env"]["RELEASE_ID"] == "${{ needs.resolve.outputs.release_id }}"
    recover_run = str(recover_step["run"])
    assert 'if [ -z "$RELEASE_ID" ]; then' in recover_run
    assert 'gh api "repos/$GITHUB_REPOSITORY/releases/$RELEASE_ID"' in recover_run
    assert "'.tag_name // empty'" in recover_run
    assert "'.draft'" in recover_run
    assert "'.immutable'" in recover_run
    assert "'.target_commitish'" in recover_run
    assert "gh release download" not in recover_run
    assert "Draft must contain exactly one $asset_name asset" in recover_run
    assert '"repos/$GITHUB_REPOSITORY/releases/assets/$asset_id"' in recover_run

    draft_step = _workflow_step(
        parsed_workflow,
        "prepare_draft",
        "Create or update matching draft",
    )
    assert draft_step["env"]["RELEASE_ID"] == "${{ needs.resolve.outputs.release_id }}"
    draft_run = str(draft_step["run"])
    assert 'if [ -n "$RELEASE_ID" ]; then' in draft_run
    assert 'gh api "repos/$GITHUB_REPOSITORY/releases/$RELEASE_ID"' in draft_run
    assert '"repos/$GITHUB_REPOSITORY/releases/$RELEASE_ID" \\\n' in draft_run
    assert '"repos/$GITHUB_REPOSITORY/releases" \\\n' in draft_run
    assert "release_exists=true" in draft_run
    assert "release_exists=false" in draft_run

    replace_run = str(
        _workflow_step(
            parsed_workflow,
            "prepare_draft",
            "Replace draft assets",
        )["run"]
    )
    assert "gh release upload" not in replace_run
    assert (
        "https://uploads.github.com/repos/$GITHUB_REPOSITORY/releases/"
        "$RELEASE_ID/assets?name=$asset_name"
    ) in replace_run


def test_release_workflow_avoids_prepublication_tag_release_lookups() -> None:
    """Only post-publication work may use GitHub's published tag endpoint."""
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    parsed_workflow = cast("dict[str, Any]", yaml.safe_load(workflow))
    tag_endpoint = "repos/$GITHUB_REPOSITORY/releases/tags/$VERSION"

    for job_name in ("resolve", "build_artifacts", "prepare_draft"):
        for step in parsed_workflow["jobs"][job_name]["steps"]:
            assert tag_endpoint not in str(step.get("run", ""))

    publication_run = _workflow_step_run(
        workflow,
        job_name="publish_release",
        step_name="Verify immutable release and assets",
    )
    assert tag_endpoint in publication_run
    assert workflow.count(tag_endpoint) == 2


def test_release_workflow_publication_state_uses_release_ids() -> None:
    """Publication lookup must use release IDs and fail closed on mismatches."""
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "DRAFT_RELEASE_ID: ${{ needs.prepare_draft.outputs.release_id }}" in workflow
    assert "PUBLISHED_RELEASE_ID: ${{ needs.resolve.outputs.release_id }}" in workflow
    assert "RELEASE_STATE: ${{ needs.resolve.outputs.release_state }}" in workflow

    publication_step = _workflow_step_run(
        workflow,
        job_name="publish_release",
        step_name="Detect live publication state",
    )

    assert 'gh api "repos/$GITHUB_REPOSITORY/releases/tags/$VERSION"' not in publication_step
    assert 'gh api "repos/$GITHUB_REPOSITORY/releases/$RELEASE_ID"' in publication_step
    assert 'case "$RELEASE_STATE" in' in publication_step
    assert "new|draft)" in publication_step
    assert "Missing release id for $RELEASE_STATE release $VERSION" in publication_step
    assert "tag_name" in publication_step
    assert "Release $VERSION resolves to tag $live_tag_name" in publication_step
    assert "Release $VERSION is neither a mutable draft nor immutable" in publication_step


def test_release_workflow_docs_dispatch_never_fails_the_release() -> None:
    """The docs site hears about beta and stable releases without risking the release."""
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    jobs = yaml.safe_load(workflow)["jobs"]
    job = jobs["notify_docs"]

    assert job["needs"] == ["resolve", "publish_release"]
    assert job["if"] == "inputs.channel != 'nightly'"
    assert job["permissions"] == {}
    assert not any("notify_docs" in str(other.get("needs", "")) for other in jobs.values())
    *guarded_steps, warning = job["steps"]
    assert all(step["continue-on-error"] is True for step in guarded_steps)
    assert guarded_steps[0]["with"]["repositories"] == "music-assistant.io"
    assert "server-release" in guarded_steps[-1]["run"]
    assert "repos/music-assistant/music-assistant.io/dispatches" in guarded_steps[-1]["run"]
    assert warning["if"] == "steps.dispatch.outcome != 'success'"
    assert "::warning" in warning["run"]


def test_release_workflow_provider_repositories_dispatch_never_fails_the_release() -> None:
    """
    The provider template and the unmaintained providers hear about each nightly and beta.

    Neither dispatch can fail the release.
    """
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    jobs = yaml.safe_load(workflow)["jobs"]
    job = jobs["notify_provider_repositories"]

    assert job["needs"] == ["resolve", "publish_release"]
    assert job["if"] == (
        "needs.resolve.outputs.is_current == 'true' && "
        "(inputs.channel == 'nightly' || inputs.channel == 'beta')"
    )
    assert job["permissions"] == {}
    assert not any(
        "notify_provider_repositories" in str(other.get("needs", "")) for other in jobs.values()
    )
    *guarded_steps, warning = job["steps"]
    assert all(step["continue-on-error"] is True for step in guarded_steps)
    repositories = ["community-provider-template", "unmaintained-providers"]
    assert guarded_steps[0]["with"]["repositories"].split() == repositories
    dispatch = guarded_steps[-1]["run"]
    assert "server-release" in dispatch
    assert f"for repo in {' '.join(repositories)}; do" in dispatch
    assert '"repos/music-assistant/$repo/dispatches"' in dispatch
    assert warning["if"] == "steps.dispatch.outcome != 'success'"
    assert "::warning" in warning["run"]


def test_release_workflow_discord_announcement_never_fails_the_release() -> None:
    """
    Discord hears about a release after its add-on update, from the run that published it.

    The announcement cannot fail the release.
    """
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    jobs = yaml.safe_load(workflow)["jobs"]
    job = jobs["announce_release"]

    assert job["needs"] == ["resolve", "update_addon"]
    assert job["if"] == (
        "inputs.channel != 'nightly' && needs.resolve.outputs.release_state != 'published'"
    )
    assert job["permissions"] == {"contents": "read"}
    assert not any("announce_release" in str(other.get("needs", "")) for other in jobs.values())
    *guarded_steps, warning = job["steps"]
    assert all(step["continue-on-error"] is True for step in guarded_steps)
    assert "python3 -m scripts.release_announcement" in guarded_steps[-1]["run"]
    install = next(step for step in guarded_steps if "anthropic" in step.get("run", ""))
    assert re.search(r"pip install anthropic==\d+\.\d+\.\d+$", install["run"].strip())
    assert warning["if"] == "steps.announce.outcome != 'success'"
    assert "::warning" in warning["run"]
    workflow_call = _workflow_triggers(yaml.safe_load(workflow))["workflow_call"]
    auto_release = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "auto-release.yml").read_text(encoding="utf-8")
    )
    for secret in (
        "ANTHROPIC_API_KEY",
        "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL",
        "DISCORD_BETA_WEBHOOK_URL",
    ):
        assert workflow_call["secrets"][secret] == {"required": False}
        assert secret in auto_release["jobs"]["trigger-release"]["secrets"]


def _release_lines(path: Path) -> dict[str, str]:
    """
    Build a released 2.10 line on stable and 2.11 RCs on rc, both as ``origin/<branch>``.

    rc is ahead of its newest RC, 2.11.0rc2, as after a fast-forward to dev for the next one.
    """
    _git(path, "tag", "2.10.0")
    _git(path, "checkout", "-b", "stable")
    commits = {"stable": _commit(path, "stable fix")}
    _git(path, "tag", "2.10.1")
    _git(path, "checkout", "dev")
    _commit(path, "feature")
    _git(path, "tag", "2.11.0b1")
    _commit(path, "first rc")
    _git(path, "tag", "2.11.0rc1")
    commits["rc2"] = _commit(path, "second rc")
    _git(path, "tag", "2.11.0rc2")
    commits["rc"] = _commit(path, "fast-forwarded to dev")
    for branch in ("stable", "rc"):
        _set_remote_branch(path, branch, commits[branch])
    return commits


def _addon_files(tmp_path: Path) -> tuple[Path, Path]:
    config = tmp_path / "config.yaml"
    config.write_text("name: Test\nversion: old\nstage: stable\n", encoding="utf-8")
    return config, tmp_path / "CHANGELOG.md"


def _set_remote_branch(path: Path, branch: str, sha: str) -> None:
    _git(path, "update-ref", f"refs/remotes/origin/{branch}", sha)


def _run_release_step(
    tmp_path: Path, job_name: str, step_name: str, env: Mapping[str, str]
) -> tuple[int, dict[str, str], str]:
    workflow = cast("dict[str, Any]", yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8")))
    # the runner fills in the workflow's env expressions; each stands in as its own name here
    script = re.sub(
        r"\$\{\{ env\.(\w+) \}\}",
        lambda match: match.group(1),
        _workflow_step(workflow, job_name, step_name)["run"],
    )
    (tmp_path / ".release-workflow").symlink_to(ROOT)
    return _run_script(tmp_path, script, env)


def _run_test_container_step(tmp_path: Path) -> tuple[int, dict[str, str], str]:
    workflow = cast(
        "dict[str, Any]",
        yaml.safe_load((ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")),
    )
    step = _workflow_step(workflow, "changes", "Determine test container and shards")
    return _run_script(tmp_path, step["run"], {"MODE": "full"})


def _run_script(
    tmp_path: Path, script: str, env: Mapping[str, str]
) -> tuple[int, dict[str, str], str]:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "gh"
    stub.write_text(STUB_GH, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    output_file = tmp_path / "github_output"
    output_file.write_text("", encoding="utf-8")
    (tmp_path / "gh.log").write_text("", encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],  # noqa: S607
        capture_output=True,
        check=False,
        cwd=tmp_path,
        env={
            **os.environ,
            # the steps run the release script, which needs this interpreter, not the system's
            "PATH": os.pathsep.join(
                [str(stub_dir), str(Path(sys.executable).parent), os.environ["PATH"]]
            ),
            "GITHUB_OUTPUT": str(output_file),
            "GITHUB_REPOSITORY": "music-assistant/server",
            "RUNNER_TEMP": str(tmp_path),
            "STUB_GH_LOG": str(tmp_path / "gh.log"),
            **env,
        },
        text=True,
    )
    lines = output_file.read_text(encoding="utf-8").splitlines()
    outputs = dict(line.split("=", 1) for line in lines)
    return result.returncode, outputs, result.stdout + result.stderr


def _api_asset(path: Path) -> dict[str, str | int]:
    return {
        "name": path.name,
        "size": path.stat().st_size,
        "state": "uploaded",
        "digest": f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}",
    }


def _write_dists(
    directory: Path, version: str, *, wheel_secrets: str | None, sdist_secrets: bool
) -> None:
    with zipfile.ZipFile(directory / f"music_assistant-{version}-py3-none-any.whl", "w") as wheel:
        wheel.writestr("music_assistant/__init__.py", "")
        if wheel_secrets is not None:
            wheel.writestr(APP_SECRETS_PATH, wheel_secrets)
    with tarfile.open(directory / f"music_assistant-{version}.tar.gz", "w:gz") as sdist:
        names = ["music_assistant/__init__.py"] + ([APP_SECRETS_PATH] if sdist_secrets else [])
        for name in names:
            sdist.addfile(tarfile.TarInfo(f"music_assistant-{version}/{name}"), io.BytesIO())


def _manifest(domain: str) -> str:
    return f"{PROVIDERS_PATH}/{domain}/manifest.json"


def _add_file(path: Path, name: str) -> str:
    file = path / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("{}\n", encoding="utf-8")
    _git(path, "add", name)
    _git(path, "commit", "-m", f"add {name}")
    return _git(path, "rev-parse", "HEAD")


def _commit(path: Path, message: str) -> str:
    state = path / "state"
    previous = state.read_text(encoding="utf-8") if state.exists() else ""
    state.write_text(f"{previous}{message}\n", encoding="utf-8")
    _git(path, "add", "state")
    _git(path, "commit", "-m", message)
    return _git(path, "rev-parse", "HEAD")


def _pin_base_image(path: Path, version: str, extra: str = "") -> None:
    (path / "Dockerfile").write_text(
        f"ARG BASE_IMAGE_VERSION={version}\nFROM ghcr.io/music-assistant/base:x\n{extra}",
        encoding="utf-8",
    )
    _git(path, "add", "Dockerfile")
    _git(path, "commit", "-m", f"pin base image {version}")


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603
        ["git", "-C", str(path), *args],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _workflow_triggers(workflow: Mapping[object, Any]) -> dict[str, Any]:
    trigger = workflow.get("on")
    if trigger is None:
        trigger = workflow[True]
    assert isinstance(trigger, dict)
    return cast("dict[str, Any]", trigger)


def _workflow_step(workflow: Mapping[str, Any], job_name: str, step_name: str) -> dict[str, Any]:
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    for step in jobs[job_name]["steps"]:
        if step.get("name") == step_name:
            return cast("dict[str, Any]", step)
    msg = f"Step {step_name!r} not found in job {job_name!r}"
    raise AssertionError(msg)


def _workflow_step_run(workflow: str, job_name: str, step_name: str) -> str:
    return str(_workflow_step(yaml.safe_load(workflow), job_name, step_name)["run"])
