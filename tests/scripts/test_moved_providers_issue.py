"""Tests for the issue that lists the providers ready to move to the community catalog."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from scripts import moved_providers_issue as issue_script
from scripts.check_moved_providers import LookupFailedError, ReadyProvider
from scripts.moved_providers_issue import (
    AUTHOR,
    CLOSING_COMMENT,
    TEAM,
    TITLE,
    GitHub,
    issue_body,
    sync_issue,
)

CHANNELS = ("nightly", "beta", "2.11")
UNRELATED = {
    "number": 3,
    "title": "Jellyfin is looking for a maintainer",
    "author": {"login": "someone"},
    "body": "Jellyfin is looking for a maintainer",
}


class FakeGh:
    """Answers the gh CLI like a repository with the given open issues."""

    def __init__(self, issues: list[dict[str, Any]]) -> None:
        """
        Initialize the answers.

        :param issues: The open issues, with their number, title, author and body.
        """
        self.issues = issues
        self.commands: list[list[str]] = []
        self.writes: list[tuple[list[str], str | None]] = []

    def run(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """Answer a gh command, and record it."""
        self.commands.append(args)
        if args[1:3] == ["issue", "list"]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(self.issues))
        self.writes.append((args[1:], kwargs.get("input")))
        return subprocess.CompletedProcess(args, 0)


def _ready(*domains: str, version: str = "1.0.0") -> list[ReadyProvider]:
    """Return ready providers that every channel offers with the same version."""
    return [
        ReadyProvider(domain, f"someone/ma-provider-{domain}", dict.fromkeys(CHANNELS, version))
        for domain in domains
    ]


def _gh(monkeypatch: pytest.MonkeyPatch, *issues: dict[str, Any]) -> FakeGh:
    """Fake the gh CLI with the given open issues."""
    fake = FakeGh(list(issues))
    monkeypatch.setattr(subprocess, "run", fake.run)
    return fake


def _listing(*domains: str, number: int = 7, version: str = "1.0.0") -> dict[str, Any]:
    """Return the open issue of the bot as it lists the given providers."""
    return {
        "number": number,
        "title": TITLE,
        "author": {"login": AUTHOR},
        "body": issue_body(_ready(*domains, version=version)),
    }


def test_nothing_happens_without_a_ready_provider_or_an_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No issue opens while no provider is ready."""
    gh = _gh(monkeypatch, UNRELATED)

    sync_issue(GitHub(), [])

    assert gh.writes == []


def test_the_issue_opens_when_a_provider_is_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ready provider opens the issue, which mentions the core team; another issue is left alone."""
    gh = _gh(monkeypatch, UNRELATED)
    ready = _ready("old_music")

    sync_issue(GitHub(), ready)

    assert gh.writes == [
        (["issue", "create", "--title", TITLE, "--body-file", "-"], issue_body(ready))
    ]
    body = issue_body(ready)
    assert body.startswith("<!-- moved-providers: old_music -->\n@music-assistant/core:")
    assert (
        "| `old_music` | 1.0.0 | [someone/ma-provider-old_music]"
        "(https://github.com/someone/ma-provider-old_music) |"
    ) in body
    assert "nightly, beta and stable 2.11" in body


def test_an_unchanged_list_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The issue is left alone while the same providers are ready with the same versions."""
    gh = _gh(monkeypatch, UNRELATED, _listing("old_music"))

    sync_issue(GitHub(), _ready("old_music"))

    assert gh.writes == []


@pytest.mark.parametrize(
    "copy",
    [{"author": {"login": "someone"}}, {"title": "Re: providers ready to move"}],
    ids=["another author", "another title"],
)
def test_an_issue_with_a_copied_marker_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, copy: dict[str, Any]
) -> None:
    """Only the bot's issue with its title counts, so a copy of its body is never changed."""
    gh = _gh(monkeypatch, {**_listing("old_music"), **copy})

    sync_issue(GitHub(), [])

    assert gh.writes == []


@pytest.mark.parametrize(
    ("listed", "ready"),
    [
        # a newer version passed
        (_listing("old_music"), _ready("old_music", version="1.1.0")),
        # a provider moved
        (_listing("old_music", "other_music"), _ready("old_music")),
    ],
)
def test_a_changed_list_updates_the_issue_quietly(
    monkeypatch: pytest.MonkeyPatch, listed: dict[str, Any], ready: list[ReadyProvider]
) -> None:
    """A change of the list without a newly ready provider updates the body, without a comment."""
    gh = _gh(monkeypatch, listed)

    sync_issue(GitHub(), ready)

    assert gh.writes == [(["issue", "edit", "7", "--body-file", "-"], issue_body(ready))]


def test_a_newly_ready_provider_is_announced(monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider that becomes ready is announced in one comment, then the body lists it."""
    gh = _gh(monkeypatch, _listing("old_music"))
    ready = _ready("new_music", "old_music", "other_music")

    sync_issue(GitHub(), ready)

    assert gh.writes == [
        (
            ["issue", "comment", "7", "--body-file", "-"],
            f"{TEAM} `new_music` and `other_music` can move out of the server now.",
        ),
        (["issue", "edit", "7", "--body-file", "-"], issue_body(ready)),
    ]


def test_a_failed_announcement_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the comment fails, the body still lists the old providers, so the next run announces."""
    gh = _gh(monkeypatch, _listing("old_music"))
    ready = _ready("new_music", "old_music")

    def refuse_comments(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[1:3] == ["issue", "comment"]:
            raise subprocess.CalledProcessError(1, args)
        return gh.run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", refuse_comments)
    with pytest.raises(subprocess.CalledProcessError):
        sync_issue(GitHub(), ready)
    assert gh.writes == []

    monkeypatch.setattr(subprocess, "run", gh.run)
    sync_issue(GitHub(), ready)

    assert [write[0][1] for write in gh.writes] == ["comment", "edit"]


def test_the_issue_closes_when_no_provider_is_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """The issue closes with a comment once no provider is ready."""
    gh = _gh(monkeypatch, UNRELATED, _listing("old_music"))

    sync_issue(GitHub(), [])

    assert gh.writes == [
        (["issue", "close", "7", "--comment", CLOSING_COMMENT, "--reason", "completed"], None)
    ]


def test_versions_that_differ_are_listed_by_channel() -> None:
    """A provider offered with different versions shows the version of each channel."""
    ready = [
        ReadyProvider(
            "old_music", "someone/old", {"nightly": "1.1.0", "beta": "1.0.0", "2.11": "1.0.0"}
        )
    ]

    assert "| 1.1.0 on nightly, 1.0.0 on beta, 1.0.0 on stable 2.11 |" in issue_body(ready)


def test_a_failed_lookup_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When the community catalog does not answer, the run fails before it reads the issue."""

    def unreachable() -> list[ReadyProvider]:
        raise LookupFailedError("catalog.music-assistant.io")

    monkeypatch.setattr(issue_script, "ready_providers", unreachable)
    gh = _gh(monkeypatch, _listing("old_music"))

    assert issue_script.main([]) == 1
    assert gh.commands == []
    assert "::error::could not ask the community catalog" in capsys.readouterr().out


def test_a_failed_update_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When gh cannot change the issue, the run fails."""
    monkeypatch.setattr(issue_script, "ready_providers", list)
    gh = _gh(monkeypatch, _listing("old_music"))

    def refuse(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[1:3] == ["issue", "list"]:
            return gh.run(args, **kwargs)
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(subprocess, "run", refuse)

    assert issue_script.main([]) == 1
    assert "::error::could not update the issue" in capsys.readouterr().out


def test_a_dry_run_reads_the_issue_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dry run prints the ready providers and the change it would make."""
    monkeypatch.setattr(issue_script, "ready_providers", lambda: _ready("old_music"))
    gh = _gh(monkeypatch)

    assert issue_script.main(["--dry-run"]) == 0
    assert gh.writes == []
    output = capsys.readouterr().out
    assert "ready: old_music 1.0.0 someone/ma-provider-old_music" in output
    assert "would run: gh issue create --title" in output
    assert issue_body(_ready("old_music")) in output
