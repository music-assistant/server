"""
Keep one issue that lists the unmaintained providers and when each moves out of the server.

A provider is unmaintained while the ``stage`` in its manifest is ``unmaintained``, and it is due to
move ``MOVE_AFTER`` after the commit that last set that stage. The issue mentions the core team when
a provider becomes due, updates its list quietly otherwise, and closes when no provider is
unmaintained. A failed lookup changes nothing.

The daily workflow ``.github/workflows/unmaintained-providers.yml`` runs it on ``dev``. It reads the
history of the manifests, so it needs a checkout with the full history of the branch. With
``--dry-run`` it reads the issue but prints what it would change.

Usage:
    uv run -m scripts.unmaintained_providers_issue [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from scripts.check_moved_providers import PROVIDERS_FOLDER, REPO_ROOT
from scripts.moved_providers_issue import README_URL, TEAM, GitHub, join_items
from scripts.moved_providers_issue import TITLE as MOVED_TITLE

# ruff: noqa: T201

TITLE = "Unmaintained providers and when they move"
STAGE = "unmaintained"
# just under three months, so that a move falls before the next minor release
MOVE_AFTER = timedelta(weeks=12)
UNMAINTAINED_REPOSITORY = "https://github.com/music-assistant/unmaintained-providers"
CLOSING_COMMENT = "No provider is unmaintained now."
GIT_TIMEOUT = 60
# finds the issue and holds the domains of the due providers it announced
_MARKER = re.compile(r"<!-- unmaintained-providers due:([a-z0-9_ ]*) -->")
# the title of the issue that looks for a maintainer, which names the provider or its domain
_MAINTAINER_ISSUE_TITLE = re.compile(r"(.+) is looking for a maintainer", re.IGNORECASE)


class HistoryError(Exception):
    """The history of the manifests could not be read."""


@dataclass(frozen=True)
class UnmaintainedProvider:
    """A provider whose manifest has the stage unmaintained."""

    domain: str
    name: str
    # the day, in UTC, the commit that set the stage landed on the branch
    since: date

    @property
    def move_date(self) -> date:
        """The day the provider is due to move out of the server."""
        return self.since + MOVE_AFTER


def unmaintained_providers(root: Path = REPO_ROOT) -> list[UnmaintainedProvider]:
    """
    Return the unmaintained providers of the checked out branch, the first to move first.

    :param root: The root of the server repository.
    :raises HistoryError: The history of a manifest could not be read.
    """
    unmaintained = [
        (path, manifest)
        for path in sorted((root / PROVIDERS_FOLDER).glob("*/manifest.json"))
        if (manifest := json.loads(path.read_text(encoding="utf-8"))).get("stage") == STAGE
    ]
    if not unmaintained:
        return []
    # a shallow history ends in a commit that seems to set the stage, with a wrong date
    if _git(root, "rev-parse", "--is-shallow-repository").strip() == "true":
        msg = "the checkout is shallow, the history of the manifests needs the full history"
        raise HistoryError(msg)
    providers = [
        UnmaintainedProvider(manifest["domain"], manifest["name"], unmaintained_since(root, path))
        for path, manifest in unmaintained
    ]
    return sorted(providers, key=lambda provider: (provider.move_date, provider.domain))


def unmaintained_since(root: Path, manifest: Path) -> date:
    """
    Return the day, in UTC, the commit that last set the stage of a manifest to unmaintained landed.

    :param root: The root of the server repository.
    :param manifest: The manifest, whose stage is unmaintained in the latest commit.
    :raises HistoryError: The history could not be read or no commit sets the stage.
    """
    path = manifest.relative_to(root).as_posix()
    # the commits that changed the manifest as they landed on the branch, newest first: the walk
    # stops at the first one with another stage, so it reads few old versions of the manifest
    log = _git(root, "log", "--first-parent", "--format=%H %cI", "--", path)
    since: str | None = None
    for line in log.splitlines():
        sha, committed = line.split()
        if _stage_at(root, sha, path) != STAGE:
            break
        since = committed
    if since is None:
        msg = f"{path}: no commit sets the stage {STAGE}"
        raise HistoryError(msg)
    return datetime.fromisoformat(since).astimezone(UTC).date()


def sync_issue(github: GitHub, providers: list[UnmaintainedProvider], today: date) -> None:
    """
    Bring the issue in line with the unmaintained providers.

    :param github: The issues of the repository.
    :param providers: The unmaintained providers, the first to move first.
    :param today: The day, in UTC, of the run.
    """
    issue = github.find_issue(TITLE, _MARKER)
    if not providers:
        if issue:
            github.close_issue(issue.number, CLOSING_COMMENT)
        return
    maintainer_issues = _maintainer_issues(github.open_issues(), providers)
    if issue is None:
        # a new issue has announced nothing: the next run announces a provider that is already due
        github.create_issue(TITLE, issue_body(providers, today, maintainer_issues, announced=False))
        return
    body = issue_body(providers, today, maintainer_issues)
    if issue.body == body:
        return
    # the comment goes first: the body records what was announced, so a failed comment is retried
    announced = _announced_domains(issue.body)
    if new := [
        provider.domain
        for provider in providers
        if provider.move_date <= today and provider.domain not in announced
    ]:
        domains = join_items(f"`{domain}`" for domain in new)
        github.comment(issue.number, f"{TEAM} {domains} can move out of the server now.")
    github.edit_issue(issue.number, body)


def issue_body(
    providers: list[UnmaintainedProvider],
    today: date,
    maintainer_issues: dict[str, int],
    *,
    announced: bool = True,
) -> str:
    """
    Return the body of the issue that lists the unmaintained providers.

    :param providers: The unmaintained providers, the first to move first.
    :param today: The day, in UTC, of the run.
    :param maintainer_issues: The number of the open issue that looks for a maintainer, by domain.
    :param announced: Whether the body records the due providers as announced to the core team.
    """
    due = [provider.domain for provider in providers if provider.move_date <= today]
    marker = f"<!-- unmaintained-providers due: {' '.join(due if announced else [])} -->"
    rows = "\n".join(
        _row(provider, provider.domain in due, maintainer_issues.get(provider.domain))
        for provider in providers
    )
    weeks = MOVE_AFTER.days // 7
    return f"""{marker}
These providers are unmaintained. A provider that nobody takes over moves out of the server \
{weeks} weeks after it became unmaintained.

| Provider | Unmaintained since | Moves on | Looking for a maintainer |
| --- | --- | --- | --- |
{rows}

When a provider is due, move it to [unmaintained-providers]({UNMAINTAINED_REPOSITORY}), as \
[Moved Providers]({README_URL}) describes: the issue "{MOVED_TITLE}" lists it once the catalog \
offers it. When someone takes a provider over, give it another stage in its manifest: that takes \
it off this list.

The dates count from the commit that set the stage. This issue updates daily and closes when no \
provider is unmaintained."""


def main(argv: list[str] | None = None) -> int:
    """
    Update the issue and return the exit code.

    :param argv: The arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--dry-run", action="store_true", help="print the changes, make none")
    args = parser.parse_args(argv)
    try:
        providers = unmaintained_providers()
    except HistoryError as err:
        print(f"::error::could not read the history of the manifests, nothing changed: {err}")
        return 1
    for provider in providers:
        print(
            f"unmaintained: {provider.domain} since {provider.since}, moves on {provider.move_date}"
        )
    if not providers:
        print("no provider is unmaintained")
    try:
        sync_issue(GitHub(dry_run=args.dry_run), providers, datetime.now(UTC).date())
    except (OSError, subprocess.SubprocessError) as err:
        print(f"::error::could not update the issue: {err}")
        return 1
    return 0


def _maintainer_issues(
    issues: list[dict[str, Any]], providers: list[UnmaintainedProvider]
) -> dict[str, int]:
    """
    Return the number of the open issue that looks for a maintainer of each provider that has one.

    :param issues: The open issues, each with its number and title.
    :param providers: The unmaintained providers.
    """
    numbers = {
        match.group(1).strip().casefold(): issue["number"]
        for issue in issues
        if (match := _MAINTAINER_ISSUE_TITLE.fullmatch(issue["title"].strip()))
    }
    return {
        provider.domain: number
        for provider in providers
        if (number := numbers.get(provider.name.casefold()) or numbers.get(provider.domain))
    }


def _row(provider: UnmaintainedProvider, due: bool, maintainer_issue: int | None) -> str:
    """
    Return the row of a provider in the table of the issue.

    :param provider: The unmaintained provider.
    :param due: Whether the provider is due to move.
    :param maintainer_issue: The number of the open issue that looks for a maintainer, if any.
    """
    move_date = f"{provider.move_date}, **due**" if due else str(provider.move_date)
    issue = f"#{maintainer_issue}" if maintainer_issue else ""
    return f"| {provider.name} (`{provider.domain}`) | {provider.since} | {move_date} | {issue} |"


def _announced_domains(body: str) -> set[str]:
    """
    Return the domains an issue body lists as due.

    :param body: The body of the issue.
    """
    match = _MARKER.search(body)
    return set(match.group(1).split()) if match else set()


def _stage_at(root: Path, commit: str, path: str) -> str | None:
    """
    Return the stage of a manifest at a commit, None when the commit removed the manifest.

    :param root: The root of the repository.
    :param commit: The commit.
    :param path: The path of the manifest in the repository.
    :raises HistoryError: git failed.
    """
    if not _git(root, "ls-tree", "--name-only", commit, "--", path).strip():
        return None
    stage: str | None = json.loads(_git(root, "show", f"{commit}:{path}")).get("stage")
    return stage


def _git(root: Path, *args: str) -> str:
    """
    Return the output of a git command in the repository.

    :param root: The root of the repository.
    :param args: The arguments of git.
    :raises HistoryError: git failed.
    """
    try:
        return subprocess.run(  # noqa: S603
            ["git", "-C", str(root), *args],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
            timeout=GIT_TIMEOUT,
        ).stdout
    except subprocess.CalledProcessError as err:
        msg = f"git {' '.join(args)}: {err.stderr.strip()}"
        raise HistoryError(msg) from err
    except (OSError, subprocess.SubprocessError) as err:
        msg = f"git {' '.join(args)}: {err}"
        raise HistoryError(msg) from err


if __name__ == "__main__":
    sys.exit(main())
