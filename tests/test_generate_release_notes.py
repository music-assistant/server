"""Tests for the generate-release-notes GitHub action script."""

from __future__ import annotations

import importlib.util
import re
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

SCRIPT_PATH = (
    Path(__file__).parent.parent
    / ".github"
    / "actions"
    / "generate-release-notes"
    / "generate_notes.py"
)

FEATURES = "🚀 Features and enhancements"
BUGFIXES = "🐛 Bugfixes"
OTHER = "Other Changes"
MAINTENANCE = "🧰 Maintenance and dependency bumps"
CONFIG = {
    "categories": [
        {"title": FEATURES, "labels": ["enhancement", "new-feature"]},
        {"title": BUGFIXES, "labels": ["bugfix"]},
        {
            "title": MAINTENANCE,
            "labels": ["maintenance"],
            "after-other": True,
            "collapse-after": 3,
        },
    ],
}
MERGED_AT = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def generate_notes(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """Load the action script with its action-only dependencies stubbed."""
    # The action script depends on PyGithub and PyYAML, which are installed ad hoc
    # in the GitHub action and not part of the project's (test) dependencies.
    github_stub = types.ModuleType("github")
    github_stub.Github = object  # type: ignore[attr-defined]
    github_stub.GithubException = type("GithubException", (Exception,), {})  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "github", github_stub)
    if importlib.util.find_spec("yaml") is None:
        monkeypatch.setitem(sys.modules, "yaml", types.ModuleType("yaml"))
    spec = importlib.util.spec_from_file_location("generate_notes", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeCommit:
    """Mimics PyGithub Commit (.sha and .commit.message/.commit.committer.date)."""

    def __init__(self, sha: str, message: str, date: datetime | None = None) -> None:
        """Initialize fake commit."""
        self.sha = sha
        self.commit = types.SimpleNamespace(
            message=message,
            committer=types.SimpleNamespace(date=date),
        )


class FakeComparison:
    """Mimics PyGithub Comparison."""

    def __init__(
        self,
        commits: list[FakeCommit],
        behind_by: int = 0,
        merge_base_commit: FakeCommit | None = None,
    ) -> None:
        """Initialize fake comparison."""
        self.commits = commits
        self.total_commits = len(commits)
        self.behind_by = behind_by
        self.merge_base_commit = merge_base_commit


class FakePR:
    """Mimics PyGithub PullRequest."""

    def __init__(
        self,
        number: int,
        merged_at: datetime | None,
        title: str = "",
        author: str = "someone",
        labels: tuple[str, ...] = (),
        body: str = "",
    ) -> None:
        """Initialize fake pull request."""
        self.number = number
        self.merged_at = merged_at
        self.title = title
        self.user = types.SimpleNamespace(login=author)
        self.labels = [types.SimpleNamespace(name=label) for label in labels]
        self.body = body
        self.html_url = f"https://github.com/music-assistant/server/pull/{number}"


class FakeRepo:
    """Mimics the PyGithub Repository calls used by get_prs_between_tags."""

    def __init__(
        self,
        comparisons: dict[tuple[str, str], FakeComparison],
        pulls: dict[int, FakePR],
        tag_commits: dict[str, FakeCommit] | None = None,
    ) -> None:
        """Initialize fake repository."""
        self.comparisons = comparisons
        self.pulls = pulls
        self.tag_commits = tag_commits or {}
        self.fetched_pulls: list[int] = []
        self.listed_pulls: list[int] = []

    def compare(self, base: str, head: str, *, comparison_commits_per_page: int) -> FakeComparison:
        """Return the preset comparison for the given base/head refs."""
        return self.comparisons[(base, head)]

    def get_pull(self, number: int) -> FakePR:
        """Return the preset pull request with the given number."""
        self.fetched_pulls.append(number)
        return self.pulls[number]

    def get_pulls(self, state: str, sort: str, direction: str) -> Iterator[FakePR]:
        """Yield the preset pull requests, newest first."""
        assert (state, sort, direction) == ("closed", "created", "desc")
        for number in sorted(self.pulls, reverse=True):
            self.listed_pulls.append(number)
            yield self.pulls[number]

    def get_git_ref(self, ref: str) -> types.SimpleNamespace:
        """Return a lightweight tag ref pointing at the preset tag commit."""
        tag_name = ref.removeprefix("tags/")
        commit = self.tag_commits[tag_name]
        return types.SimpleNamespace(object=types.SimpleNamespace(type="commit", sha=commit.sha))

    def get_commit(self, sha: str) -> FakeCommit:
        """Return the preset commit with the given sha."""
        for commit in self.tag_commits.values():
            if commit.sha == sha:
                return commit
        raise KeyError(sha)


class FakeGithub:
    """Mimics the PyGithub calls that look up the labels of the frontend PRs."""

    def __init__(self, labels: dict[int, tuple[str, ...]], error: Exception | None = None) -> None:
        """Initialize fake client with the labels of the frontend PRs by their number."""
        self.labels = labels
        self.error = error

    def get_repo(self, name: str) -> FakeGithub:
        """Return the fake frontend repository."""
        assert name == "music-assistant/frontend"
        return self

    def get_issues(self, state: str, labels: list[str]) -> list[types.SimpleNamespace]:
        """Return the closed issues and PRs that have all of the given labels."""
        assert state == "closed"
        if self.error:
            raise self.error
        return [
            types.SimpleNamespace(
                number=number, labels=[types.SimpleNamespace(name=name) for name in names]
            )
            for number, names in self.labels.items()
            if set(labels) <= set(names)
        ]


def _frontend_line(number: int, title: str = "Improve the frontend") -> str:
    """Return a change the way the frontend's own release notes list it."""
    url = f"https://github.com/music-assistant/frontend/pull/{number}"
    return f"- {title} (by @someone in [#{number}]({url}))"


def _frontend_bump(number: int, sections: dict[str, list[str]]) -> FakePR:
    """Return a frontend bump PR that lists the given lines by section title."""
    body = "\n\n".join(f"## {title}\n\n" + "\n".join(lines) for title, lines in sections.items())
    title = f"⬆️ Update music-assistant-frontend to 2.17.{number}"
    return FakePR(number, MERGED_AT, title, labels=("dependencies",), body=body)


def test_linear_release_filters_prs_merged_before_previous_tag(
    generate_notes: types.ModuleType,
) -> None:
    """Beta/nightly/patch releases: previous tag is an ancestor of the branch."""
    tag_commit = FakeCommit("tagsha", "2.9.0b1 release", datetime(2026, 6, 1, tzinfo=UTC))
    comparison = FakeComparison(
        commits=[
            FakeCommit("aaa", "Add feature (#200)"),
            FakeCommit("bbb", "Improve thing (#150)"),
        ],
    )
    repo = FakeRepo(
        comparisons={("2.9.0b1", "headsha"): comparison},
        pulls={
            200: FakePR(200, datetime(2026, 6, 5, tzinfo=UTC)),
            150: FakePR(150, datetime(2026, 1, 10, tzinfo=UTC)),
        },
        tag_commits={"2.9.0b1": tag_commit},
    )

    prs = generate_notes.get_prs_between_tags(repo, "2.9.0b1", "headsha")

    assert [pr.number for pr in prs] == [200]


def test_pr_number_only_taken_from_commit_title_not_body(
    generate_notes: types.ModuleType,
) -> None:
    """PRs merely mentioned in a commit body did not ship in this comparison."""
    tag_commit = FakeCommit("tagsha", "2.10.1 release", datetime(2026, 1, 1, tzinfo=UTC))
    comparison = FakeComparison(
        commits=[
            FakeCommit(
                "aaa",
                "Skip a Spotify track Spotify refuses (#6171)\n\n"
                "the dynamic-refill test file belongs to #5557, "
                "an enhancement that is not on stable",
            ),
        ],
    )
    repo = FakeRepo(
        comparisons={("2.10.1", "headsha"): comparison},
        pulls={
            6171: FakePR(6171, datetime(2026, 2, 1, tzinfo=UTC)),
            5557: FakePR(5557, datetime(2026, 2, 1, tzinfo=UTC)),
        },
        tag_commits={"2.10.1": tag_commit},
    )

    prs = generate_notes.get_prs_between_tags(repo, "2.10.1", "headsha")

    assert [pr.number for pr in prs] == [6171]
    assert 5557 not in repo.fetched_pulls


def test_minor_release_with_diverged_previous_tag(
    generate_notes: types.ModuleType,
) -> None:
    """
    Generate notes for a minor release whose previous tag diverged.

    For a minor release (e.g. 2.9.0) the previous stable tag (2.8.9) lives on the
    old stable branch, which diverged from dev at the 2.8.0 branch point. The notes
    must include everything merged to dev since the branch point, except PRs that
    already shipped in the 2.8.x patch releases.
    """
    merge_base = FakeCommit("mbsha", "2.8.0 release", datetime(2026, 3, 25, tzinfo=UTC))
    head_comparison = FakeComparison(
        commits=[
            # Merged to dev well before the 2.8.9 tag date: must be included
            FakeCommit("aaa", "Add feature X (#100)"),
            # Cherry-picked to stable and released as a 2.8.x patch: must be excluded
            FakeCommit("bbb", "Fix bug Y (#50)"),
            # Only the title counts, so the PR referenced in the body is not included
            FakeCommit("ccc", "Improve Z (#120)\n\nfixes #10"),
        ],
        behind_by=3,
        merge_base_commit=merge_base,
    )
    base_comparison = FakeComparison(
        commits=[
            # Body mentions #120 but only the first line identifies the released PR
            FakeCommit("ddd", "Fix bug Y (#50)\n\nRelates to #120"),
        ],
    )
    # 2.8.9 was tagged long after most of the 2.9.0 content was merged to dev
    tag_commit = FakeCommit("tagsha", "2.8.9 release", datetime(2026, 6, 3, tzinfo=UTC))
    repo = FakeRepo(
        comparisons={
            ("2.8.9", "headsha"): head_comparison,
            ("mbsha", "2.8.9"): base_comparison,
        },
        pulls={
            100: FakePR(100, datetime(2026, 4, 20, tzinfo=UTC)),
            50: FakePR(50, datetime(2026, 5, 1, tzinfo=UTC)),
            120: FakePR(120, datetime(2026, 6, 5, tzinfo=UTC)),
            10: FakePR(10, datetime(2026, 1, 1, tzinfo=UTC)),
        },
        tag_commits={"2.8.9": tag_commit},
    )

    prs = generate_notes.get_prs_between_tags(repo, "2.8.9", "headsha")

    assert [pr.number for pr in prs] == [100, 120]


def test_big_release_fetches_only_the_last_prs_one_by_one(
    generate_notes: types.ModuleType,
) -> None:
    """The PRs of a big release come from the list of closed PRs, except for a few old ones."""
    released = [5, *range(1001, 1201)]
    not_merged = 1100
    repo = FakeRepo(
        comparisons={
            ("2.9.0b1", "headsha"): FakeComparison(
                [FakeCommit(str(number), f"Improve thing (#{number})") for number in released]
            )
        },
        pulls={
            number: FakePR(number, None if number == not_merged else MERGED_AT)
            for number in range(1, 1301)
        },
        tag_commits={
            "2.9.0b1": FakeCommit("tagsha", "2.9.0b1 release", datetime(2026, 6, 1, tzinfo=UTC))
        },
    )

    prs = generate_notes.get_prs_between_tags(repo, "2.9.0b1", "headsha")

    assert [pr.number for pr in prs] == [number for number in released if number != not_merged]
    assert repo.fetched_pulls == [5, *range(1001, 1010)]
    # The list is not read all the way back to the oldest PR
    assert min(repo.listed_pulls) > 1000


def test_filter_dependency_bumps(generate_notes: types.ModuleType) -> None:
    """Inlined bumps are always dropped; other bumps keep only the latest one."""
    merged_at = datetime(2026, 6, 1, tzinfo=UTC)
    deps = ("dependencies",)
    prs = [
        FakePR(1, merged_at, "⬆️ Update music-assistant-frontend to 2.17.1", labels=deps),
        FakePR(2, merged_at, "Fix a bug"),
        FakePR(3, merged_at, "Bump aiohttp from 3.11.0 to 3.12.0", labels=deps),
        FakePR(4, merged_at, "⬆️ Update music-assistant-models to 1.1.100", labels=deps),
        FakePR(5, merged_at, "Bump aiohttp from 3.12.0 to 3.13.0", labels=deps),
        FakePR(6, merged_at, "⬆️ Update music-assistant-frontend to 2.17.2", labels=deps),
        FakePR(7, merged_at, "Add a feature"),
    ]

    filtered = generate_notes.filter_dependency_bumps(prs)

    assert [pr.number for pr in filtered] == [2, 5, 7]


def test_filter_dependency_bumps_drop_all(generate_notes: types.ModuleType) -> None:
    """With drop_all every labeled dependency bump is dropped, unlabeled PRs never."""
    merged_at = datetime(2026, 6, 1, tzinfo=UTC)
    deps = ("dependencies",)
    prs = [
        FakePR(1, merged_at, "Bump pytest from 9.0.3 to 9.1.1", labels=deps),
        FakePR(2, merged_at, "Fix a bug"),
        FakePR(3, merged_at, "⬆️ Update music-assistant-frontend to 2.17.2", labels=deps),
        FakePR(4, merged_at, "Bump stages for various providers"),
        FakePR(5, merged_at, "Bump `aiosendspin` to 9.1.1", labels=deps),
        FakePR(6, merged_at, "Bump the music-assistant-libs group with 2 updates", labels=deps),
    ]

    filtered = generate_notes.filter_dependency_bumps(prs, drop_all=True)

    assert [pr.number for pr in filtered] == [2, 4]


def test_write_outputs_hands_notes_over_via_file(
    generate_notes: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The notes land in the file; the step output only carries the file path."""
    notes_file = tmp_path / "release-notes.md"
    output_file = tmp_path / "github-output"
    monkeypatch.setenv("RELEASE_NOTES_FILE", str(notes_file))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
    notes = "# Notes\n" + ("- a change\n" * 10_000)

    generate_notes.write_outputs(notes, ["alice", "bob"])

    assert notes_file.read_text() == notes
    output = output_file.read_text()
    assert f"release-notes-file={notes_file}" in output
    assert "- a change" not in output
    assert "contributors<<EOF\nalice,bob\nEOF" in output


def test_notes_are_shrunk_to_fit_body_limit(
    generate_notes: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oversized notes lose maintenance entries first and gain a full-changelog link."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "music-assistant/server")
    merged_at = datetime(2026, 6, 1, tzinfo=UTC)
    config = {
        "categories": [
            {"title": "🐛 Bugfixes", "labels": ["bugfix"]},
            {
                "title": "🧰 Maintenance",
                "labels": ["maintenance"],
                "after-other": True,
                "collapse-after": 3,
            },
        ],
    }
    categories = {
        "🐛 Bugfixes": [
            FakePR(number, merged_at, f"Fix issue number {number}") for number in range(1, 4)
        ],
        "🧰 Maintenance": [
            FakePR(number, merged_at, f"Maintenance chore number {number}")
            for number in range(100, 140)
        ],
    }
    uncategorized: list[FakePR] = []
    maintenance = categories["🧰 Maintenance"]

    def render() -> str:
        return cast(
            "str",
            generate_notes.generate_release_notes(
                config, categories, uncategorized, [], "2.9.13", None, None
            ),
        )

    limit = len(render()) - 500
    monkeypatch.setattr(generate_notes, "MAX_BODY_CHARS", limit)

    notes = generate_notes.shrink_notes_to_limit(
        render, config, categories, uncategorized, "2.9.13", "2.10.0"
    )

    assert len(notes) <= limit
    # All bugfixes survive; only the maintenance tail was dropped
    for number in range(1, 4):
        assert f"#{number})" in notes
    assert 0 < len(maintenance) < 40
    assert "compare/2.9.13...2.10.0" in notes


def test_categorize_prs_excludes_title_prefixes(generate_notes: types.ModuleType) -> None:
    """PRs matching an excluded title prefix never appear in the notes."""
    merged_at = datetime(2026, 6, 1, tzinfo=UTC)
    config = {
        "categories": [{"title": "🐛 Bugfixes", "labels": ["bugfix"]}],
        "exclude-title-prefixes": ["Lokalise", "[Backport to stable]"],
    }
    prs = [
        FakePR(1, merged_at, "Fix a bug", labels=("bugfix",)),
        FakePR(2, merged_at, "Lokalise translations update"),
        FakePR(3, merged_at, "Lokalise: Translations update"),
        FakePR(4, merged_at, "[Backport to stable] 2.9.4"),
        FakePR(5, merged_at, "Add a feature"),
    ]

    categories, uncategorized = generate_notes.categorize_prs(prs, config)

    assert [pr.number for pr in categories["🐛 Bugfixes"]] == [1]
    assert [pr.number for pr in uncategorized] == [5]


def test_extract_frontend_changes_skips_noise(generate_notes: types.ModuleType) -> None:
    """Translation syncs and dependency bumps in frontend PR bodies are skipped."""
    merged_at = datetime(2026, 6, 1, tzinfo=UTC)
    dependabot = "@[dependabot[bot]](https://github.com/apps/dependabot)"
    prs = [
        FakePR(
            1,
            merged_at,
            "⬆️ Update music-assistant-frontend to 2.17.294",
            body=(
                "## What's changed\n"
                "- Fix the player card layout (by @someone in #100)\n"
                "- Lokalise translations update (by @github-actions[bot] in #101)\n"
                "- Lokalise: Translations update (by @marcelveldt in #102)\n"
                f"- Bump @types/node from 24.1.0 to 24.2.0 (by {dependabot} in #103)\n"
                "- Drop the @vueuse/core wrapper (by @someone-else in #104)\n"
            ),
        ),
    ]

    changes, contributors = generate_notes.extract_frontend_changes(prs, CONFIG)

    assert [change.line for change in changes[OTHER]] == [
        "- Fix the player card layout (by @someone in #100)",
        "- Drop the @vueuse/core wrapper (by @someone-else in #104)",
    ]
    assert contributors == {"someone", "someone-else"}


def test_extract_frontend_changes_takes_every_change_once(
    generate_notes: types.ModuleType,
) -> None:
    """Every bump PR adds all its changes, except those an earlier one already listed."""
    first = [_frontend_line(number) for number in range(1, 31)]
    second = [_frontend_line(number) for number in range(31, 61)]
    prs = [
        _frontend_bump(1000, {FEATURES: first}),
        _frontend_bump(1001, {FEATURES: first + second, MAINTENANCE: [_frontend_line(61)]}),
        _frontend_bump(1002, {BUGFIXES: [_frontend_line(62, "Fix #5 in the player bar")]}),
    ]

    changes, _ = generate_notes.extract_frontend_changes(prs, CONFIG)

    assert {title: [change.number for change in found] for title, found in changes.items()} == {
        FEATURES: list(range(1, 61)),
        MAINTENANCE: [61],
        BUGFIXES: [62],
    }


def test_noteworthy_changes_come_first(
    generate_notes: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Noteworthy changes lead their section, followed by the new features."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "music-assistant/server")
    prs = [
        FakePR(1, MERGED_AT, "Enhancement", labels=("enhancement",)),
        FakePR(2, MERGED_AT, "New feature", labels=("new-feature",)),
        FakePR(3, MERGED_AT, "Noteworthy", labels=("enhancement", "noteworthy-change")),
        FakePR(4, MERGED_AT, "Unlabelled"),
        FakePR(5, MERGED_AT, "Noteworthy unlabelled", labels=("noteworthy-change",)),
        _frontend_bump(
            6,
            {
                FEATURES: [_frontend_line(11), _frontend_line(12)],
                BUGFIXES: [_frontend_line(13), _frontend_line(14)],
            },
        ),
    ]
    github = FakeGithub(
        {12: ("new-feature",), 14: ("bugfix", "noteworthy-change"), 99: ("noteworthy-change",)}
    )

    categories, uncategorized = generate_notes.categorize_prs(prs[:-1], CONFIG)
    frontend_changes, _ = generate_notes.extract_frontend_changes(prs, CONFIG)
    generate_notes.prioritize_frontend_changes(github, frontend_changes)
    notes = generate_notes.generate_release_notes(
        CONFIG, categories, uncategorized, [], "2.11.0", frontend_changes
    )

    listed = [
        line if line.startswith("#") else int(re.findall(r"#(\d+)", line)[0])
        for line in notes.splitlines()
        if line.startswith(("### ", "- "))
    ]
    assert listed == [
        f"### {FEATURES}",
        *(3, 2, 1),
        "### 🎨 Frontend Changes",
        *(14, 12, 11, 13),
        f"### {OTHER}",
        *(5, 4),
    ]


def test_frontend_changes_stay_without_their_labels(generate_notes: types.ModuleType) -> None:
    """A failing label lookup leaves the frontend changes in their own order."""
    changes, _ = generate_notes.extract_frontend_changes(
        [_frontend_bump(1, {FEATURES: [_frontend_line(11), _frontend_line(12)]})], CONFIG
    )
    github = FakeGithub({12: ("new-feature",)}, error=generate_notes.GithubException())

    generate_notes.prioritize_frontend_changes(github, changes)

    assert [change.number for change in changes[FEATURES]] == [11, 12]


def test_header_links_to_all_commits(
    generate_notes: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The notes link to the comparison with the previous release."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "music-assistant/server")

    notes = generate_notes.generate_release_notes(CONFIG, {}, [], [], "2.11.0", version="2.11.1")

    assert (
        "_Changes since [2.11.0](https://github.com/music-assistant/server/releases/tag/2.11.0)"
        " · [See all commits]"
        "(https://github.com/music-assistant/server/compare/2.11.0...2.11.1)_"
    ) in notes.splitlines()


def test_big_release_keeps_the_most_important_changes(
    generate_notes: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release the size of 2.11.0 fits, and loses its least important changes."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "music-assistant/server")
    title = "Describe in a few words what this change means for a user"
    noteworthy = "noteworthy-change"
    # The noteworthy changes come last, where they would be the first to go
    prs = [
        *(FakePR(n, MERGED_AT, title, labels=("enhancement",)) for n in range(1000, 1519)),
        *(FakePR(n, MERGED_AT, title, labels=("bugfix",)) for n in range(2000, 2497)),
        *(FakePR(n, MERGED_AT, title, labels=("maintenance",)) for n in range(3000, 3835)),
        FakePR(2999, MERGED_AT, title, labels=("bugfix", noteworthy)),
        FakePR(3999, MERGED_AT, title, labels=("maintenance", noteworthy)),
    ]
    bump = _frontend_bump(
        4000,
        {
            FEATURES: [_frontend_line(n, title) for n in range(5000, 5346)],
            BUGFIXES: [_frontend_line(n, title) for n in range(6000, 6223)],
            MAINTENANCE: [_frontend_line(n, title) for n in range(7000, 7217)],
        },
    )
    github = FakeGithub({6222: ("bugfix", noteworthy), 7216: ("maintenance", noteworthy)})
    categories, uncategorized = generate_notes.categorize_prs(prs, CONFIG)
    frontend_changes, _ = generate_notes.extract_frontend_changes([bump], CONFIG)
    generate_notes.prioritize_frontend_changes(github, frontend_changes)

    def render() -> str:
        return cast(
            "str",
            generate_notes.generate_release_notes(
                CONFIG, categories, uncategorized, [], "2.10.16", frontend_changes, None, "2.11.0"
            ),
        )

    assert len(render()) > generate_notes.MAX_BODY_CHARS
    notes = generate_notes.shrink_notes_to_limit(
        render, CONFIG, categories, uncategorized, "2.10.16", "2.11.0", frontend_changes
    )

    # The limit is used in full, give or take the last dropped line
    limit = generate_notes.MAX_BODY_CHARS
    assert limit - 200 < len(notes) <= limit
    for number in (2999, 3999):
        assert f"#{number})" in notes
    for number in (6222, 7216):
        assert f"[#{number}]" in notes
    assert len(categories[MAINTENANCE]) == len(frontend_changes[MAINTENANCE]) == 1
    assert len(categories[FEATURES]) == 519
    assert len(frontend_changes[FEATURES]) == 346
    # Both repos lose the same share of their bugfixes
    server_share = len(categories[BUGFIXES]) / 498
    frontend_share = len(frontend_changes[BUGFIXES]) / 223
    assert 0 < server_share < 1
    assert server_share == pytest.approx(frontend_share, abs=0.01)


def test_enhancements_are_dropped_before_new_features(generate_notes: types.ModuleType) -> None:
    """The drop order runs from maintenance up to new features, then the noteworthy changes."""
    prs = [
        *(FakePR(number, MERGED_AT, labels=("new-feature",)) for number in (1, 2, 3)),
        FakePR(4, MERGED_AT, labels=("enhancement",)),
        FakePR(5, MERGED_AT, labels=("bugfix",)),
        FakePR(6, MERGED_AT),
        FakePR(7, MERGED_AT, labels=("maintenance",)),
        FakePR(8, MERGED_AT, labels=("maintenance", "noteworthy-change")),
    ]
    bump = _frontend_bump(9, {FEATURES: [_frontend_line(number) for number in (11, 12, 13, 14)]})
    categories, uncategorized = generate_notes.categorize_prs(prs, CONFIG)
    frontend_changes, _ = generate_notes.extract_frontend_changes([bump], CONFIG)
    generate_notes.prioritize_frontend_changes(FakeGithub({14: ("new-feature",)}), frontend_changes)

    order = generate_notes.get_drop_order(CONFIG, categories, uncategorized, frontend_changes)

    dropped = [changes.pop().number for changes in order]
    assert dropped[:3] == [7, 6, 5]
    assert set(dropped[3:7]) == {4, 11, 12, 13}
    assert set(dropped[7:11]) == {1, 2, 3, 14}
    assert dropped[11:] == [8]
