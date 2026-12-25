"""
Keep one issue that lists the providers the community catalog is ready to take over from the server.

A provider is ready when ``ready_providers`` in ``scripts/check_moved_providers.py`` says so. The
issue mentions the core team when it opens and when a provider becomes ready, updates its list
quietly otherwise, and closes when no provider is ready. A failed lookup changes nothing.

The daily workflow ``.github/workflows/moved-providers.yml`` runs it on ``dev``. With
``--dry-run`` it reads the issue but prints what it would change.

Usage:
    uv run -m scripts.moved_providers_issue [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from scripts.check_moved_providers import (
    LookupFailedError,
    ReadyProvider,
    channel_name,
    ready_providers,
)

# ruff: noqa: T201

TEAM = "@music-assistant/core"
TITLE = "Providers ready to move to the community catalog"
# the author of the issue as gh names it: the bot whose token the workflow uses
AUTHOR = "app/musicassistant-bot"
ISSUE_FIELDS = "number,title,author,body"
README_URL = (
    "https://github.com/music-assistant/server/blob/dev/"
    "music_assistant/controllers/community_catalog/README.md#moved-providers"
)
EXAMPLE_PULL_REQUEST = 8318
CLOSING_COMMENT = "No provider is ready to move now."
GH_TIMEOUT = 60
# finds the issue and holds the domains it lists
_MARKER = re.compile(r"<!-- moved-providers:([a-z0-9_ ]*) -->")


@dataclass(frozen=True)
class Issue:
    """An open issue of the repository."""

    number: int
    body: str


class GitHub:
    """The issues of the repository, through the gh CLI."""

    def __init__(self, dry_run: bool = False) -> None:
        """
        Initialize the client.

        :param dry_run: Print the changes instead of making them.
        """
        self.dry_run = dry_run

    def open_issues(self) -> list[dict[str, Any]]:
        """Return the open issues, each with its number, title, author and body."""
        output = subprocess.run(  # noqa: S603
            ["gh", "issue", "list", "--state", "open", "--limit", "1000", "--json", ISSUE_FIELDS],  # noqa: S607
            stdout=subprocess.PIPE,
            text=True,
            check=True,
            timeout=GH_TIMEOUT,
        ).stdout
        issues: list[dict[str, Any]] = json.loads(output)
        return issues

    def find_issue(self, title: str, marker: re.Pattern[str]) -> Issue | None:
        """
        Return the open issue of the bot with a title and a marker in its body, if there is one.

        :param title: The title of the issue.
        :param marker: The pattern its body holds.
        """
        return next(
            (
                Issue(issue["number"], issue["body"])
                for issue in self.open_issues()
                if issue["title"] == title
                and issue["author"]["login"] == AUTHOR
                and marker.search(issue["body"])
            ),
            None,
        )

    def create_issue(self, title: str, body: str) -> None:
        """
        Open an issue.

        :param title: The title of the issue.
        :param body: The body of the issue.
        """
        self._write(["issue", "create", "--title", title, "--body-file", "-"], body)

    def edit_issue(self, number: int, body: str) -> None:
        """
        Replace the body of an issue.

        :param number: The number of the issue.
        :param body: The new body.
        """
        self._write(["issue", "edit", str(number), "--body-file", "-"], body)

    def comment(self, number: int, body: str) -> None:
        """
        Comment on an issue.

        :param number: The number of the issue.
        :param body: The comment.
        """
        self._write(["issue", "comment", str(number), "--body-file", "-"], body)

    def close_issue(self, number: int, comment: str) -> None:
        """
        Close an issue as completed, with a comment.

        :param number: The number of the issue.
        :param comment: The closing comment.
        """
        self._write(["issue", "close", str(number), "--comment", comment, "--reason", "completed"])

    def _write(self, args: list[str], body: str | None = None) -> None:
        """
        Run a gh command that changes the repository, or print it in a dry run.

        :param args: The arguments of gh.
        :param body: The text gh reads from stdin.
        """
        if self.dry_run:
            print(f"would run: gh {shlex.join(args)}")
            if body is not None:
                print(body)
            return
        subprocess.run(["gh", *args], input=body, text=True, check=True, timeout=GH_TIMEOUT)  # noqa: S603, S607


def sync_issue(github: GitHub, ready: list[ReadyProvider]) -> None:
    """
    Bring the issue in line with the providers that are ready to move.

    :param github: The issues of the repository.
    :param ready: The providers that are ready to move.
    """
    issue = github.find_issue(TITLE, _MARKER)
    if not ready:
        if issue:
            github.close_issue(issue.number, CLOSING_COMMENT)
        return
    body = issue_body(ready)
    if issue is None:
        github.create_issue(TITLE, body)
        return
    if issue.body == body:
        return
    # the comment goes first: the body records what was announced, so a failed comment is retried
    listed = _listed_domains(issue.body)
    if new := [provider.domain for provider in ready if provider.domain not in listed]:
        domains = join_items(f"`{domain}`" for domain in new)
        github.comment(issue.number, f"{TEAM} {domains} can move out of the server now.")
    github.edit_issue(issue.number, body)


def issue_body(ready: list[ReadyProvider]) -> str:
    """
    Return the body of the issue that lists the providers that are ready to move.

    :param ready: The providers that are ready to move.
    """
    marker = f"<!-- moved-providers: {' '.join(provider.domain for provider in ready)} -->"
    channels = join_items(channel_name(channel) for channel in ready[0].versions)
    rows = "\n".join(
        f"| `{provider.domain}` | {_versions_text(provider.versions)} "
        f"| [{provider.repository}](https://github.com/{provider.repository}) |"
        for provider in ready
    )
    return f"""{marker}
{TEAM}: these providers can move out of the server. The community catalog offers each with a \
version that passed on {channels}, the channels a pull request into `dev` reaches.

| Provider | Version | Catalog repository |
| --- | --- | --- |
{rows}

A provider moves in one pull request into `dev`, like #{EXAMPLE_PULL_REQUEST}:

- add its domain to `MOVED_PROVIDER_DOMAINS` in \
`music_assistant/controllers/community_catalog/constants.py`
- remove its folder from `music_assistant/providers` and its tests from `tests/providers`
- run pre-commit: it drops its requirements that nothing else needs from `requirements_all.txt` \
and its English texts from `music_assistant/translations/en.json`
- remove its lines from the lint baselines in `scripts/lint_baselines`
- remove the other references to it in the code
- update its docs on music-assistant.io (`beta` branch): it now comes from the community catalog

[Moved Providers]({README_URL}) has the details. This issue updates daily and closes when no \
provider is ready."""


def join_items(items: Iterable[str]) -> str:
    """
    Return items as a reader lists them: a, b and c.

    :param items: The items.
    """
    *rest, last = items
    return f"{', '.join(rest)} and {last}" if rest else last


def main(argv: list[str] | None = None) -> int:
    """
    Update the issue and return the exit code.

    :param argv: The arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--dry-run", action="store_true", help="print the changes, make none")
    args = parser.parse_args(argv)
    try:
        ready = ready_providers()
    except LookupFailedError as err:
        print(f"::error::could not ask the community catalog, nothing changed: {err}")
        return 1
    for provider in ready:
        print(f"ready: {provider.domain} {_versions_text(provider.versions)} {provider.repository}")
    if not ready:
        print("no provider is ready to move")
    try:
        sync_issue(GitHub(dry_run=args.dry_run), ready)
    except (OSError, subprocess.SubprocessError) as err:
        print(f"::error::could not update the issue: {err}")
        return 1
    return 0


def _listed_domains(body: str) -> set[str]:
    """
    Return the domains an issue body lists.

    :param body: The body of the issue.
    """
    match = _MARKER.search(body)
    return set(match.group(1).split()) if match else set()


def _versions_text(versions: dict[str, str]) -> str:
    """
    Return the versions of a provider, one when every channel offers the same.

    :param versions: The version that passed, by channel.
    """
    if len(set(versions.values())) == 1:
        return next(iter(versions.values()))
    return ", ".join(
        f"{version} on {channel_name(channel)}" for channel, version in versions.items()
    )


if __name__ == "__main__":
    sys.exit(main())
