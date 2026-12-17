"""Tests for the issue that lists the unmaintained providers and when they move."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from scripts import unmaintained_providers_issue as issue_script
from scripts.moved_providers_issue import AUTHOR, TEAM, GitHub
from scripts.unmaintained_providers_issue import (
    CLOSING_COMMENT,
    MOVE_AFTER,
    TITLE,
    HistoryError,
    UnmaintainedProvider,
    issue_body,
    sync_issue,
    unmaintained_providers,
)

TODAY = date(2026, 12, 13)
MAINTAINER_ISSUE = {
    "number": 8222,
    "title": "Audible is looking for a maintainer",
    "author": {"login": "someone"},
    "body": "Audible is looking for a maintainer",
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


def _provider(domain: str, since: date, name: str | None = None) -> UnmaintainedProvider:
    """Return an unmaintained provider."""
    return UnmaintainedProvider(domain, name or domain.title(), since)


def _gh(monkeypatch: pytest.MonkeyPatch, *issues: dict[str, Any]) -> FakeGh:
    """Fake the gh CLI with the given open issues."""
    fake = FakeGh(list(issues))
    monkeypatch.setattr(subprocess, "run", fake.run)
    return fake


def _listing(providers: list[UnmaintainedProvider], today: date = TODAY) -> dict[str, Any]:
    """Return the open issue of the bot as it lists the given providers on a day."""
    return {
        "number": 7,
        "title": TITLE,
        "author": {"login": AUTHOR},
        "body": issue_body(providers, today, {}),
    }


def _commit(repo: Path, domain: str, stage: str | None, day: str, indent: int | None = 2) -> None:
    """Commit a manifest of a provider with a stage, or its removal, as landed on a day."""
    manifest = repo / "music_assistant" / "providers" / domain / "manifest.json"
    if stage is None:
        manifest.unlink()
    else:
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(
            json.dumps({"domain": domain, "name": domain.title(), "stage": stage}, indent=indent)
            + "\n",
            encoding="utf-8",
        )
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_AUTHOR_DATE": f"{day}T12:00:00+00:00",
        "GIT_COMMITTER_DATE": f"{day}T12:00:00+00:00",
    }
    _git("-C", str(repo), "add", "-A", env=env)
    _git("-C", str(repo), "commit", "-q", "-m", f"{domain} {stage}", env=env)


def _git(*args: str, env: dict[str, str] | None = None) -> None:
    """Run a git command."""
    subprocess.run(["git", *args], check=True, env=env)  # noqa: S603, S607


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Return an empty git repository."""
    _git("init", "-q", str(tmp_path))
    return tmp_path


def test_the_since_date_is_the_commit_that_set_the_stage(repo: Path) -> None:
    """A provider is unmaintained since the commit that set the stage, not a later change."""
    _commit(repo, "audible", "stable", "2026-01-05")
    _commit(repo, "audible", "unmaintained", "2026-03-02")
    _commit(repo, "other", "stable", "2026-04-01")
    # a reformat rewrites the line with the stage but keeps the stage
    _commit(repo, "audible", "unmaintained", "2026-05-01", indent=None)

    assert unmaintained_providers(repo) == [_provider("audible", date(2026, 3, 2))]


def test_the_latest_change_to_unmaintained_counts(repo: Path) -> None:
    """When a provider went back to another stage and to unmaintained again, the latest counts."""
    _commit(repo, "jellyfin", "stable", "2025-06-24")
    _commit(repo, "jellyfin", "unmaintained", "2025-10-15")
    _commit(repo, "jellyfin", "stable", "2026-04-01")
    _commit(repo, "jellyfin", "unmaintained", "2026-04-30")

    assert unmaintained_providers(repo) == [_provider("jellyfin", date(2026, 4, 30))]


def test_a_provider_that_came_back_counts_from_its_return(repo: Path) -> None:
    """A provider that left the server and came back unmaintained counts from its return."""
    _commit(repo, "qqmusic", "unmaintained", "2026-01-05")
    _commit(repo, "qqmusic", None, "2026-02-02")
    _commit(repo, "qqmusic", "unmaintained", "2026-06-01")

    assert unmaintained_providers(repo) == [_provider("qqmusic", date(2026, 6, 1))]


def test_providers_are_sorted_by_move_date(repo: Path) -> None:
    """The provider that moves first comes first; other stages are left out."""
    _commit(repo, "zebra", "unmaintained", "2026-02-01")
    _commit(repo, "audible", "unmaintained", "2026-05-01")
    _commit(repo, "stable_one", "stable", "2026-06-01")

    assert [provider.domain for provider in unmaintained_providers(repo)] == ["zebra", "audible"]


def test_a_stage_that_is_not_committed_fails(repo: Path) -> None:
    """A stage the history does not hold gives no date."""
    _commit(repo, "audible", "stable", "2026-01-05")
    (repo / "music_assistant/providers/audible/manifest.json").write_text(
        json.dumps({"domain": "audible", "name": "Audible", "stage": "unmaintained"}),
        encoding="utf-8",
    )

    with pytest.raises(HistoryError, match="no commit sets the stage"):
        unmaintained_providers(repo)


def test_a_shallow_checkout_fails(repo: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """A shallow clone would date the stage at its oldest commit, so it fails instead."""
    _commit(repo, "audible", "unmaintained", "2026-01-05")
    _commit(repo, "other", "stable", "2026-02-01")
    clone = tmp_path_factory.mktemp("clone")
    _git("clone", "-q", "--depth", "1", f"file://{repo}", str(clone))

    with pytest.raises(HistoryError, match="shallow"):
        unmaintained_providers(clone)


def test_no_unmaintained_provider_reads_no_history(tmp_path: Path) -> None:
    """Without an unmaintained provider git is not asked, so any checkout works."""
    manifest = tmp_path / "music_assistant/providers/audible/manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"domain": "audible", "stage": "stable"}), encoding="utf-8")

    assert unmaintained_providers(tmp_path) == []


@pytest.mark.parametrize(
    ("today", "due"),
    [(date(2026, 3, 1), False), (date(2026, 3, 2), True), (date(2026, 3, 3), True)],
    ids=["the day before", "the move date", "the day after"],
)
def test_a_provider_is_due_on_its_move_date(today: date, due: bool) -> None:
    """A provider is due from its move date, twelve weeks after the stage was set."""
    provider = _provider("audible", date(2025, 12, 8))

    assert provider.move_date == date(2026, 3, 2) == provider.since + MOVE_AFTER
    body = issue_body([provider], today, {})
    assert ("| Audible (`audible`) | 2025-12-08 | 2026-03-02, **due** |  |" in body) is due
    assert body.startswith(f"<!-- unmaintained-providers due:{' audible' if due else ' '} -->")


def test_the_issue_text() -> None:
    """The issue lists each provider with its move date and links its maintainer issue."""
    providers = [
        _provider("jellyfin", date(2026, 9, 1), "Jellyfin Media Server Library"),
        _provider("audible", date(2026, 12, 13)),
    ]

    body = issue_body(providers, TODAY, {"audible": 8222})

    assert body.startswith(
        "<!-- unmaintained-providers due: jellyfin -->\nThese providers are unmaintained."
    )
    assert (
        "| Jellyfin Media Server Library (`jellyfin`) | 2026-09-01 | 2026-11-24, **due** |  |"
        in (body)
    )
    assert "| Audible (`audible`) | 2026-12-13 | 2027-03-07 | #8222 |" in body
    assert "https://github.com/music-assistant/unmaintained-providers" in body


def test_nothing_happens_without_an_unmaintained_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """No issue opens while no provider is unmaintained."""
    gh = _gh(monkeypatch, MAINTAINER_ISSUE)

    sync_issue(GitHub(), [], TODAY)

    assert gh.writes == []


def test_the_issue_opens_with_the_maintainer_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unmaintained provider opens the issue, linked to the issue that looks for a maintainer."""
    gh = _gh(monkeypatch, MAINTAINER_ISSUE)
    providers = [_provider("audible", TODAY)]

    sync_issue(GitHub(), providers, TODAY)

    assert gh.writes == [
        (
            ["issue", "create", "--title", TITLE, "--body-file", "-"],
            issue_body(providers, TODAY, {"audible": 8222}),
        )
    ]


@pytest.mark.parametrize(
    ("title", "provider"),
    [
        ("Jellyfin is looking for a maintainer", _provider("jellyfin", TODAY, "Jellyfin Server")),
        ("Snapcast Is Looking For A Maintainer", _provider("snapcast", TODAY)),
    ],
    ids=["by domain", "by name, in any case"],
)
def test_the_maintainer_issue_is_found_by_name_or_domain(
    monkeypatch: pytest.MonkeyPatch, title: str, provider: UnmaintainedProvider
) -> None:
    """The issue that looks for a maintainer names the provider or its domain."""
    gh = _gh(monkeypatch, {**MAINTAINER_ISSUE, "number": 3, "title": title})

    sync_issue(GitHub(), [provider], TODAY)

    assert "| #3 |" in str(gh.writes[0][1])


def test_an_unchanged_list_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The issue is left alone on a later day while no provider changes or becomes due."""
    providers = [_provider("audible", date(2026, 12, 1))]
    gh = _gh(monkeypatch, _listing(providers))

    sync_issue(GitHub(), providers, date(2026, 12, 20))

    assert gh.writes == []


@pytest.mark.parametrize(
    ("listed", "now"),
    [
        # another provider became unmaintained
        (
            [_provider("audible", date(2026, 12, 1))],
            [_provider("audible", date(2026, 12, 1)), _provider("tidal", TODAY)],
        ),
        # a provider found a maintainer
        (
            [_provider("audible", date(2026, 12, 1)), _provider("tidal", TODAY)],
            [_provider("tidal", TODAY)],
        ),
        # a due provider stays due
        (
            [_provider("old", date(2026, 1, 1)), _provider("audible", date(2026, 12, 1))],
            [_provider("old", date(2026, 1, 1))],
        ),
    ],
)
def test_a_changed_list_updates_the_issue_quietly(
    monkeypatch: pytest.MonkeyPatch,
    listed: list[UnmaintainedProvider],
    now: list[UnmaintainedProvider],
) -> None:
    """A change of the list without a newly due provider updates the body, without a comment."""
    gh = _gh(monkeypatch, _listing(listed))

    sync_issue(GitHub(), now, TODAY)

    assert gh.writes == [(["issue", "edit", "7", "--body-file", "-"], issue_body(now, TODAY, {}))]


def test_a_newly_due_provider_is_announced(monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider that becomes due is announced in one comment, then the body lists it as due."""
    providers = [
        _provider("old", date(2026, 1, 1)),
        _provider("audible", date(2026, 9, 1)),
        _provider("tidal", date(2026, 9, 10)),
        _provider("spotify", TODAY),
    ]
    gh = _gh(monkeypatch, _listing(providers, today=date(2026, 9, 1)))

    sync_issue(GitHub(), providers, TODAY)

    assert gh.writes == [
        (
            ["issue", "comment", "7", "--body-file", "-"],
            f"{TEAM} `audible` and `tidal` can move out of the server now.",
        ),
        (["issue", "edit", "7", "--body-file", "-"], issue_body(providers, TODAY, {})),
    ]


def test_a_provider_that_is_due_when_the_issue_opens_is_announced_by_the_next_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new issue records no provider as announced, so the next run announces the due one."""
    providers = [_provider("audible", date(2026, 1, 1))]
    opened = issue_body(providers, TODAY, {}, announced=False)
    gh = _gh(monkeypatch)

    sync_issue(GitHub(), providers, TODAY)

    assert gh.writes == [(["issue", "create", "--title", TITLE, "--body-file", "-"], opened)]
    assert "**due**" in opened

    gh = _gh(monkeypatch, {**_listing(providers), "body": opened})

    sync_issue(GitHub(), providers, TODAY)

    assert gh.writes == [
        (
            ["issue", "comment", "7", "--body-file", "-"],
            f"{TEAM} `audible` can move out of the server now.",
        ),
        (["issue", "edit", "7", "--body-file", "-"], issue_body(providers, TODAY, {})),
    ]


def test_the_issue_closes_when_no_provider_is_unmaintained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The issue closes with a comment once no provider is unmaintained."""
    gh = _gh(monkeypatch, MAINTAINER_ISSUE, _listing([_provider("audible", TODAY)]))

    sync_issue(GitHub(), [], TODAY)

    assert gh.writes == [
        (["issue", "close", "7", "--comment", CLOSING_COMMENT, "--reason", "completed"], None)
    ]


def test_a_failed_lookup_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When the history cannot be read, the run fails before it reads the issue."""

    def unreadable() -> list[UnmaintainedProvider]:
        raise HistoryError("the checkout is shallow")

    monkeypatch.setattr(issue_script, "unmaintained_providers", unreadable)
    gh = _gh(monkeypatch, _listing([_provider("audible", TODAY)]))

    assert issue_script.main([]) == 1
    assert gh.commands == []
    assert "::error::could not read the history of the manifests" in capsys.readouterr().out


def test_a_dry_run_reads_the_issue_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dry run prints the unmaintained providers and the change it would make."""
    providers = [_provider("audible", date(2026, 12, 1))]
    monkeypatch.setattr(issue_script, "unmaintained_providers", lambda: providers)
    gh = _gh(monkeypatch)

    assert issue_script.main(["--dry-run"]) == 0
    assert gh.writes == []
    output = capsys.readouterr().out
    assert "unmaintained: audible since 2026-12-01, moves on 2027-02-23" in output
    assert "would run: gh issue create --title" in output
