"""Tests for the decision whether an installed community provider may load."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from music_assistant.controllers.community_catalog.gate import Decision, Verdict, evaluate
from music_assistant.controllers.community_catalog.models import (
    IndexProvider,
    IndexStatus,
    IndexVersion,
    InstalledProvider,
)
from tests.controllers.community_catalog.conftest import ADDED, RELEASED

VERSION = "1.0.0"
HASH = "aaaa"
INSTALLED = InstalledProvider(
    version=VERSION, repository="someone/repo", commit="0123abcd", content_hash=HASH
)
URL = "https://example.org/why"
NEWER = "2.0.0"
PRERELEASE = "3.0.0"


def _entry(
    status: IndexStatus = IndexStatus.LISTED,
    *,
    versions: dict[str, str] | None = None,
    blocked_versions: dict[str, str] | None = None,
    latest: str | None = None,
) -> IndexProvider:
    """
    Return a provider of the index.

    :param status: Whether the catalog offers the provider.
    :param versions: The content hash of each version; the installed one when omitted.
    :param blocked_versions: The reason of each blocked version.
    :param latest: The latest version; the first of the versions when omitted.
    """
    versions = {VERSION: HASH} if versions is None else versions
    return IndexProvider(
        status=status,
        repository="someone/repo",
        manifest={},
        added=ADDED,
        reason="Sends the library elsewhere" if status != IndexStatus.LISTED else None,
        reason_url=URL,
        latest=latest or next(iter(versions), None),
        versions={
            version: IndexVersion(
                commit="0123abcd",
                folder="foo",
                content_hash=content_hash,
                requirements=[],
                released=RELEASED,
            )
            for version, content_hash in versions.items()
        },
        blocked_versions=blocked_versions or {},
    )


@pytest.mark.parametrize(
    ("folder_hash", "entry", "has_index", "own_channel", "expected"),
    # the installed version is VERSION, never failed
    [
        pytest.param(
            HASH, None, False, False, Decision(Verdict.CATALOG_UNREACHABLE), id="no kept copy"
        ),
        pytest.param(
            HASH,
            _entry(IndexStatus.BLOCKED),
            True,
            True,
            Decision(Verdict.BLOCKED, "Sends the library elsewhere", URL),
            id="blocked",
        ),
        pytest.param(
            HASH,
            _entry(blocked_versions={VERSION: "Leaks the password"}),
            True,
            True,
            Decision(Verdict.BLOCKED, "Leaks the password", URL),
            id="blocked version",
        ),
        pytest.param(
            HASH,
            _entry(
                versions={VERSION: HASH, NEWER: "bbbb"},
                latest=NEWER,
                blocked_versions={VERSION: "Leaks the password"},
            ),
            True,
            True,
            Decision(Verdict.BLOCKED, "Leaks the password", URL, NEWER),
            id="blocked version, latest on offer",
        ),
        pytest.param(
            HASH,
            _entry(
                versions={VERSION: HASH, NEWER: "bbbb"},
                latest=NEWER,
                blocked_versions={VERSION: "Leaks the password"},
            ),
            True,
            False,
            Decision(Verdict.BLOCKED, "Leaks the password", URL),
            id="blocked version in a copy of another channel",
        ),
        pytest.param(
            HASH,
            _entry(IndexStatus.BLOCKED),
            True,
            False,
            Decision(Verdict.BLOCKED, "Sends the library elsewhere", URL),
            id="block in a copy of another channel",
        ),
        pytest.param(HASH, _entry(), True, False, Decision(Verdict.LOAD), id="other channel"),
        pytest.param(
            "bbbb",
            _entry(),
            True,
            False,
            Decision(Verdict.CATALOG_UNREACHABLE),
            id="other channel, folder changed",
        ),
        pytest.param(HASH, None, True, True, Decision(Verdict.NOT_LISTED), id="not listed"),
        pytest.param(
            HASH,
            _entry(versions={NEWER: HASH}),
            True,
            True,
            Decision(Verdict.SWITCH, version=NEWER),
            id="version not listed",
        ),
        pytest.param(
            HASH,
            _entry(versions={VERSION: "cccc"}),
            True,
            True,
            Decision(Verdict.SWITCH, version=VERSION),
            id="version listed with other content",
        ),
        pytest.param(
            HASH,
            _entry(versions={NEWER: HASH}, latest="3.0.0"),
            True,
            True,
            Decision(Verdict.NOT_FOR_THIS_VERSION),
            id="version not listed, latest without a version record",
        ),
        pytest.param(
            HASH,
            _entry(IndexStatus.WITHDRAWN, versions={NEWER: HASH}),
            True,
            True,
            Decision(Verdict.NOT_FOR_THIS_VERSION),
            id="version not listed, withdrawn",
        ),
        pytest.param(
            HASH,
            _entry(versions={NEWER: HASH}, blocked_versions={NEWER: "Leaks the password"}),
            True,
            True,
            Decision(Verdict.NOT_FOR_THIS_VERSION),
            id="version not listed, latest blocked",
        ),
        pytest.param(
            "bbbb", _entry(), True, True, Decision(Verdict.REINSTALL), id="folder changed"
        ),
        pytest.param(None, _entry(), True, True, Decision(Verdict.REINSTALL), id="no folder"),
        pytest.param(HASH, _entry(), True, True, Decision(Verdict.LOAD), id="listed"),
        pytest.param(
            HASH,
            _entry(versions={VERSION: HASH, NEWER: "bbbb"}, latest=NEWER),
            True,
            True,
            Decision(Verdict.LOAD, version=NEWER),
            id="update on offer",
        ),
        pytest.param(
            "bbbb",
            _entry(versions={VERSION: HASH, NEWER: "bbbb"}, latest=NEWER),
            True,
            True,
            Decision(Verdict.REINSTALL),
            id="update on offer, folder changed",
        ),
        pytest.param(
            HASH,
            _entry(
                versions={VERSION: HASH, NEWER: "bbbb"},
                latest=NEWER,
                blocked_versions={NEWER: "Leaks the password"},
            ),
            True,
            True,
            Decision(Verdict.LOAD),
            id="update to a blocked version",
        ),
        pytest.param(
            HASH,
            _entry(IndexStatus.WITHDRAWN, versions={VERSION: HASH, NEWER: "bbbb"}, latest=NEWER),
            True,
            True,
            Decision(Verdict.LOAD),
            id="update of a withdrawn provider",
        ),
        pytest.param(
            HASH, _entry(IndexStatus.WITHDRAWN), True, True, Decision(Verdict.LOAD), id="withdrawn"
        ),
    ],
)
def test_evaluate(
    folder_hash: str | None,
    entry: IndexProvider | None,
    has_index: bool,
    own_channel: bool,
    expected: Decision,
) -> None:
    """The first rule that matches decides."""
    decision = evaluate(INSTALLED, folder_hash, entry, has_index=has_index, own_channel=own_channel)

    assert decision == expected


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        pytest.param(
            _entry(versions={NEWER: HASH}),
            Decision(Verdict.NOT_FOR_THIS_VERSION),
            id="version not listed, latest failed",
        ),
        pytest.param(
            _entry(versions={VERSION: HASH, NEWER: "bbbb"}, latest=NEWER),
            Decision(Verdict.LOAD),
            id="latest failed",
        ),
        pytest.param(
            _entry(
                versions={VERSION: HASH, NEWER: "bbbb"},
                latest=NEWER,
                blocked_versions={VERSION: "Leaks the password"},
            ),
            Decision(Verdict.BLOCKED, "Leaks the password", URL),
            id="blocked version, latest failed",
        ),
        pytest.param(
            _entry(versions={VERSION: HASH, NEWER: "bbbb", "3.0.0": "cccc"}, latest="3.0.0"),
            Decision(Verdict.LOAD, version="3.0.0"),
            id="newer than the failed version",
        ),
    ],
)
def test_evaluate_failed_version(entry: IndexProvider, expected: Decision) -> None:
    """A version the server went back from is neither switched to nor offered."""
    installed = replace(INSTALLED, failed_version=NEWER)

    assert evaluate(installed, HASH, entry, has_index=True, own_channel=True) == expected


@pytest.mark.parametrize(
    ("installed", "changes", "expected"),
    # the installed version is VERSION, the latest one NEWER and the pre-release PRERELEASE
    [
        pytest.param({}, {}, Decision(Verdict.LOAD, version=PRERELEASE), id="on"),
        pytest.param({"prereleases": False}, {}, Decision(Verdict.LOAD, version=NEWER), id="off"),
        pytest.param(
            {"version": PRERELEASE}, {}, Decision(Verdict.LOAD), id="pre-release installed, on"
        ),
        pytest.param(
            {"version": PRERELEASE, "prereleases": False},
            {},
            Decision(Verdict.LOAD, version=NEWER),
            id="pre-release installed, off",
        ),
        pytest.param(
            {"version": "0.1.0"},
            {},
            Decision(Verdict.SWITCH, version=PRERELEASE),
            id="version not listed",
        ),
        pytest.param(
            {"failed_prerelease": PRERELEASE},
            {},
            Decision(Verdict.LOAD, version=NEWER),
            id="pre-release failed",
        ),
        pytest.param(
            {"failed_version": NEWER},
            {},
            Decision(Verdict.LOAD, version=PRERELEASE),
            id="latest version failed",
        ),
        pytest.param(
            {"failed_prerelease": PRERELEASE, "failed_version": NEWER},
            {},
            Decision(Verdict.LOAD),
            id="both failed",
        ),
        pytest.param(
            {"failed_prerelease": PRERELEASE},
            {"latest": PRERELEASE, "prerelease": None},
            Decision(Verdict.LOAD),
            id="pre-release failed, now the latest version",
        ),
        pytest.param(
            {"version": NEWER, "failed_prerelease": PRERELEASE},
            {"latest": VERSION},
            Decision(Verdict.LOAD),
            id="newer pre-release failed, on",
        ),
        pytest.param(
            {"version": NEWER, "failed_prerelease": PRERELEASE, "prereleases": False},
            {"latest": VERSION},
            Decision(Verdict.LOAD, version=VERSION),
            id="newer pre-release failed, off",
        ),
        pytest.param(
            {"version": NEWER, "failed_prerelease": PRERELEASE},
            {"latest": VERSION, "blocked_versions": {NEWER: "Leaks the password"}},
            Decision(Verdict.BLOCKED, "Leaks the password", URL, VERSION),
            id="newer pre-release failed, installed one blocked",
        ),
        pytest.param(
            {},
            {"blocked_versions": {PRERELEASE: "Leaks the password"}},
            Decision(Verdict.LOAD, version=NEWER),
            id="pre-release blocked",
        ),
        pytest.param(
            {}, {"prerelease": None}, Decision(Verdict.LOAD, version=NEWER), id="no pre-release"
        ),
        pytest.param(
            {},
            {"latest": None},
            Decision(Verdict.LOAD, version=PRERELEASE),
            id="only a pre-release",
        ),
        pytest.param({}, {"status": IndexStatus.WITHDRAWN}, Decision(Verdict.LOAD), id="withdrawn"),
    ],
)
def test_evaluate_prereleases(
    installed: dict[str, Any], changes: dict[str, Any], expected: Decision
) -> None:
    """The pre-release is offered while the provider gets those, else the latest version."""
    versions = dict.fromkeys((VERSION, NEWER, PRERELEASE), HASH)
    entry = replace(_entry(versions=versions, latest=NEWER), prerelease=PRERELEASE)

    decision = evaluate(
        replace(INSTALLED, **{"prereleases": True, **installed}),
        HASH,
        replace(entry, **changes),
        has_index=True,
        own_channel=True,
    )

    assert decision == expected
