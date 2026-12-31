"""Tests for the manifests in the list of community providers."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from music_assistant.controllers.community_catalog.listing import (
    available_provider,
    installed_manifest,
    installed_provider,
)
from music_assistant.controllers.community_catalog.models import (
    CommunityProvider,
    IndexProvider,
    IndexStatus,
    IndexVersion,
    InstalledProvider,
)
from music_assistant.helpers.provider_manifest import manifest_from_dict
from tests.controllers.community_catalog.conftest import ADDED, RELEASED

if TYPE_CHECKING:
    from pathlib import Path

DOMAIN = "comm_frame"
VALID = {
    "id": "send_to_frame",
    "label": "Show on the picture frame",
    "media_types": ["album"],
    "scope": "library.read",
}
# one valid action next to a broken one, an unknown scope and a label of two lines
MANIFEST: dict[str, Any] = {
    "type": "plugin",
    "domain": DOMAIN,
    "name": "Frame",
    "description": "test provider",
    "codeowners": ["@someone"],
    "menu_actions": [
        {"id": "broken", "label": None},
        VALID,
        {**VALID, "id": "unknown_scope", "scope": "everything"},
        {**VALID, "id": "two_lines", "label": "Show\non the frame"},
    ],
}
LOGGER = logging.getLogger(__name__)


def test_index_manifest_carries_only_checked_actions() -> None:
    """A provider of the index is listed with only the menu actions that pass the rules."""
    entry = IndexProvider(
        status=IndexStatus.LISTED,
        repository="someone/frame",
        manifest=MANIFEST,
        added=ADDED,
        latest="1.0.0",
        versions={"1.0.0": IndexVersion("commit", DOMAIN, "hash", [], RELEASED)},
    )

    provider = available_provider(DOMAIN, entry, LOGGER)

    assert provider is not None
    assert [action.id for action in provider.manifest.menu_actions] == ["send_to_frame"]


async def test_folder_manifest_carries_only_checked_actions(tmp_path: Path) -> None:
    """An installed provider listed from its folder carries only the checked menu actions."""
    folder = tmp_path / DOMAIN
    folder.mkdir()
    (folder / "manifest.json").write_text(json.dumps(MANIFEST))
    mass = MagicMock()
    mass.get_provider_manifests.return_value = []
    installer = MagicMock()
    installer.live_folder.return_value = folder

    manifest = await installed_manifest(mass, installer, DOMAIN, None, LOGGER)

    assert manifest is not None
    assert [action.id for action in manifest.menu_actions] == ["send_to_frame"]


def test_index_without_tag_and_notes_parses() -> None:
    """An index kept before the release notes were added still parses."""
    data = {
        "status": "listed",
        "repository": "someone/frame",
        "manifest": MANIFEST,
        "added": ADDED,
        "latest": "1.0.0",
        "versions": {
            "1.0.0": {
                "commit": "c",
                "folder": DOMAIN,
                "content_hash": "h",
                "requirements": [],
                "released": RELEASED,
            }
        },
    }

    entry = IndexProvider.from_dict(data)

    assert entry.notes is None
    assert entry.versions["1.0.0"].tag is None
    assert entry.release_url("1.0.0") is None
    assert IndexProvider.from_dict({**data, "notes": "Text"}).notes == "Text"


@pytest.mark.parametrize(
    ("tag", "url"),
    [
        ("v1.0.0", "https://github.com/someone/frame/releases/tag/v1.0.0"),
        ("frame-v1.0.0", "https://github.com/someone/frame/releases/tag/frame-v1.0.0"),
        ("a/b c", "https://github.com/someone/frame/releases/tag/a/b%20c"),
        (None, None),
    ],
)
def test_release_url(tag: str | None, url: str | None) -> None:
    """The release link is built from the tag the index lists, None without one."""
    assert _entry(tag).release_url("1.0.0") == url
    assert _entry(tag).release_url("2.0.0") is None


def test_available_provider_links_the_release_without_notes() -> None:
    """A provider that is not installed gets the release link but not the notes."""
    provider = available_provider(DOMAIN, _entry(), LOGGER)

    assert provider is not None
    assert provider.release_url == "https://github.com/someone/frame/releases/tag/v1.0.0"
    assert provider.release_notes is None


def test_installed_provider_with_update_to_latest_carries_notes() -> None:
    """The notes of the latest version are listed while an update to it is on offer."""
    provider = _installed(_entry(), update="1.0.0")

    assert provider.release_notes == "Fixed things"
    assert provider.release_url == "https://github.com/someone/frame/releases/tag/v1.0.0"


def test_installed_provider_without_update_has_no_notes() -> None:
    """The notes are not listed when there is no update, but the release link is."""
    provider = _installed(_entry(), update=None)

    assert provider.release_notes is None
    assert provider.release_url is not None


def test_installed_provider_without_tag_has_no_release_url() -> None:
    """An index that lists no tag gives no release link."""
    provider = _installed(_entry(tag=None), update="1.0.0")

    assert provider.release_url is None


@pytest.mark.parametrize(
    ("prereleases", "version", "released", "notes"),
    [(True, "2.0.0", "2026-12-01", "Please test"), (False, "1.0.0", RELEASED, "Fixed things")],
)
def test_installed_provider_describes_the_version_on_offer(
    prereleases: bool, version: str, released: str, notes: str
) -> None:
    """The version, date, link and notes are of the pre-release only while it is on offer."""
    provider = _installed(_with_prerelease(), update=version, prereleases=prereleases)

    assert provider.prereleases is prereleases
    assert provider.prerelease_version == "2.0.0"
    assert provider.latest_version == version
    assert provider.released == released
    assert provider.release_url == f"https://github.com/someone/frame/releases/tag/v{version}"
    assert provider.release_notes == notes


def test_installed_provider_without_update_shows_the_newest_version() -> None:
    """Without an update, such as after it failed, the pre-release is what this server gets."""
    assert _installed(_with_prerelease(), update=None, prereleases=True).latest_version == "2.0.0"
    assert _installed(_with_prerelease(), update=None).latest_version == "1.0.0"


@pytest.mark.parametrize(
    ("prereleases", "latest", "failed"),
    [(True, "2.0.0", "2.0.0"), (False, "1.0.0", "1.0.0")],
)
def test_installed_provider_names_the_failed_version_to_try_again(
    prereleases: bool, latest: str, failed: str
) -> None:
    """When the pre-release and the latest version both failed, the list names the one shown."""
    provider = _installed(
        _with_prerelease(),
        update=None,
        prereleases=prereleases,
        failed_version="1.0.0",
        failed_prerelease="2.0.0",
    )

    assert (provider.latest_version, provider.failed_version) == (latest, failed)


def test_installed_prerelease_stays_known_after_a_newer_one() -> None:
    """The list tells that the installed version is a pre-release, whatever is on offer now."""
    entry = _with_prerelease()
    newer = replace(entry.versions["2.0.0"], tag="v3.0.0")
    entry = replace(entry, versions={**entry.versions, "3.0.0": newer}, prerelease="3.0.0")

    assert _installed(entry, update="3.0.0", version="2.0.0").installed_prerelease is True
    assert _installed(entry, update="3.0.0", version="1.0.0").installed_prerelease is False


@pytest.mark.parametrize(
    ("changes", "prerelease_version"),
    [
        ({}, "2.0.0"),
        ({"prerelease": None}, None),
        ({"blocked_versions": {"2.0.0": "Leaks the password"}}, None),
        ({"status": IndexStatus.WITHDRAWN}, None),
    ],
)
def test_prerelease_version(changes: dict[str, Any], prerelease_version: str | None) -> None:
    """The list names the pre-release only when the catalog lets it be installed."""
    entry = replace(_with_prerelease(), **changes)

    assert _installed(entry, update=None).prerelease_version == prerelease_version


def test_available_provider_offers_the_latest_version() -> None:
    """A provider that is not installed is offered in its latest version, not its pre-release."""
    provider = available_provider(DOMAIN, _with_prerelease(), LOGGER)

    assert provider is not None
    assert provider.latest_version == "1.0.0"
    assert provider.prerelease_version == "2.0.0"


def _with_prerelease() -> IndexProvider:
    entry = _entry()
    prerelease = IndexVersion("commit", DOMAIN, "hash", [], "2026-12-01", "v2.0.0", prerelease=True)
    return replace(
        entry,
        versions={**entry.versions, "2.0.0": prerelease},
        prerelease="2.0.0",
        prerelease_notes="Please test",
    )


def _entry(tag: str | None = "v1.0.0", notes: str | None = "Fixed things") -> IndexProvider:
    return IndexProvider(
        status=IndexStatus.LISTED,
        repository="someone/frame",
        manifest=MANIFEST,
        added=ADDED,
        latest="1.0.0",
        versions={"1.0.0": IndexVersion("commit", DOMAIN, "hash", [], RELEASED, tag)},
        notes=notes,
    )


def _installed(
    entry: IndexProvider, update: str | None, *, version: str = "0.9.0", **changes: Any
) -> CommunityProvider:
    installed = InstalledProvider(version, entry.repository, "commit", "hash", **changes)
    manifest = manifest_from_dict(entry.manifest)[0]
    return installed_provider(DOMAIN, installed, manifest, entry, entry, None, update, None)
