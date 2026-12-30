"""Models of the community catalog: the index the registry publishes and the API results."""

from __future__ import annotations

from base64 import b64encode
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import quote

from awesomeversion import AwesomeVersion
from mashumaro import DataClassDictMixin
from music_assistant_models.config_entries import (
    ProviderError,  # noqa: TC002 - mashumaro resolves field types at runtime
)
from music_assistant_models.provider import (
    ProviderManifest,  # noqa: TC002 - mashumaro resolves field types at runtime
)

from music_assistant.controllers.community_catalog.constants import STATE_SCHEMA


class IndexStatus(StrEnum):
    """Whether the catalog offers a provider."""

    LISTED = "listed"
    # offered no longer; what is installed keeps loading
    WITHDRAWN = "withdrawn"
    # may not load at all
    BLOCKED = "blocked"


class CommunityProviderState(StrEnum):
    """Where a community provider stands on this server."""

    AVAILABLE = "available"
    INSTALLED = "installed"
    UPDATE_AVAILABLE = "update_available"
    RESTART_REQUIRED = "restart_required"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"
    WITHDRAWN = "withdrawn"


@dataclass
class IndexVersion(DataClassDictMixin):
    """A released version of a provider in the index."""

    commit: str
    # the folder of the provider in its repository
    folder: str
    content_hash: str
    requirements: list[str]
    released: str
    # the tag of its release on GitHub
    tag: str | None = None
    prerelease: bool = False


@dataclass
class IndexProvider(DataClassDictMixin):
    """A provider in the index."""

    status: IndexStatus
    # owner/name of the repository on GitHub
    repository: str
    # the manifest of the latest version, parsed only where it is used
    manifest: dict[str, Any]
    # when the provider entered the catalog
    added: str
    reason: str | None = None
    reason_url: str | None = None
    maintainers: list[str] = field(default_factory=list)
    icon_svg: str | None = None
    latest: str | None = None
    versions: dict[str, IndexVersion] = field(default_factory=dict)
    # the reason, by version
    blocked_versions: dict[str, str] = field(default_factory=dict)
    # the release notes of the latest version, as Markdown
    notes: str | None = None
    # a version newer than the latest one, only for a server that gets pre-releases
    prerelease: str | None = None
    # the release notes of the pre-release, as Markdown
    prerelease_notes: str | None = None

    @property
    def icon(self) -> str | None:
        """Return the icon as a data URI, which a client can show as an image but not as markup."""
        if not self.icon_svg:
            return None
        return f"data:image/svg+xml;base64,{b64encode(self.icon_svg.encode()).decode('ascii')}"

    def release_url(self, version: str | None) -> str | None:
        """
        Return the GitHub page of the release of a version, None when the index has no tag for it.

        :param version: The version to link to.
        """
        release = self.versions.get(version) if version else None
        if release is None or not release.tag:
            return None
        return f"https://github.com/{self.repository}/releases/tag/{quote(release.tag)}"

    @property
    def offered_prerelease(self) -> str | None:
        """Return the pre-release the catalog has, None when it has none that may be installed."""
        return self.prerelease if self._may_install(self.prerelease) else None

    def offered_version(self, installed: InstalledProvider | None = None) -> str | None:
        """
        Return the version the catalog offers to this server, None when it offers none.

        A pre-release is only offered while the installed provider gets those, and a version
        this server went back from is not offered.

        :param installed: What is installed, None when the provider is not installed.
        """
        versions = [self.latest]
        if installed is not None:
            if installed.prereleases:
                versions.insert(0, self.prerelease)
            versions = [version for version in versions if not installed.has_failed(version)]
        return next((version for version in versions if self._may_install(version)), None)

    def is_prerelease(self, version: str) -> bool:
        """
        Return whether the catalog has a version as a pre-release.

        :param version: The version to look up.
        """
        release = self.versions.get(version)
        return release is not None and release.prerelease

    def release_notes(self, version: str | None) -> str | None:
        """
        Return the release notes of a version as Markdown, None when the index has none for it.

        :param version: The version to describe.
        """
        if version is None:
            return None
        if version == self.prerelease:
            return self.prerelease_notes
        return self.notes if version == self.latest else None

    def _may_install(self, version: str | None) -> bool:
        """
        Return whether the catalog lets a version be installed.

        :param version: The version, None for one the catalog does not have.
        """
        return (
            self.status == IndexStatus.LISTED
            and version in self.versions
            and version not in self.blocked_versions
        )


@dataclass
class CatalogIndex(DataClassDictMixin):
    """The index of the community catalog for one channel."""

    schema: int
    channel: str
    generated: str
    providers: dict[str, IndexProvider] = field(default_factory=dict)


@dataclass
class InstalledProvider(DataClassDictMixin):
    """The version of a community provider that is installed."""

    version: str
    # owner/name of the repository on GitHub
    repository: str
    commit: str
    content_hash: str
    # this version loaded on this server once
    verified: bool = False
    # the version that was live before, kept to go back to
    previous_version: str | None = None
    # staged, becomes live at the next start of the server
    pending_version: str | None = None
    # a version this server went back from, which it installs again only when the admin asks
    failed_version: str | None = None
    # what the app tells the admin about this provider until it is dismissed: "moved"
    notice: str | None = None
    # whether the admin wants its pre-releases
    prereleases: bool = False
    # like failed_version, for a pre-release: both can be on offer at the same time
    failed_prerelease: str | None = None

    def has_failed(self, version: str | None) -> bool:
        """
        Return whether this server went back from a version.

        :param version: The version, None for one the catalog does not have.
        """
        return version is not None and version in (self.failed_version, self.failed_prerelease)

    def is_newer_than(self, version: str) -> bool:
        """
        Return whether the installed version is newer than another one.

        :param version: The other version.
        """
        return AwesomeVersion(self.version) > AwesomeVersion(version)


@dataclass
class CatalogState(DataClassDictMixin):
    """What the server keeps about the community catalog next to the kept copy of the index."""

    schema: int = STATE_SCHEMA
    index_etag: str | None = None
    # by domain
    installed: dict[str, InstalledProvider] = field(default_factory=dict)
    # the moved providers the server installed by itself, which it never does again
    moved: list[str] = field(default_factory=list)


@dataclass
class CommunityProvider(DataClassDictMixin):
    """A provider of the community catalog, as the app shows it."""

    domain: str
    # owner/name of the repository on GitHub
    repository: str
    maintainers: list[str]
    # a data URI for an image element, like providers/icon returns
    icon: str | None
    # the manifest of the installed version, else the one of the latest version in the index
    manifest: ProviderManifest
    state: CommunityProviderState
    installed_version: str | None = None
    # the version an update installs, else the newest one this server gets: a pre-release only
    # while prereleases is on
    latest_version: str | None = None
    # the version an update installs, whatever the state
    update_version: str | None = None
    # the version that becomes active at the next start of the server
    pending_version: str | None = None
    # a version this server went back from; installed again only when the admin asks for it
    failed_version: str | None = None
    # when the provider entered the catalog
    added: str | None = None
    # when latest_version was released
    released: str | None = None
    # the GitHub page of the release of latest_version
    release_url: str | None = None
    # the release notes of latest_version as Markdown, only while an update to it is on offer
    release_notes: str | None = None
    # what the catalog says about a provider it blocked or withdrew, and where it explains it
    reason: str | None = None
    reason_url: str | None = None
    # why an installed provider does not run, as its settings entries show it
    error: ProviderError | None = None
    notice: str | None = None
    # whether this server gets the pre-releases of an installed provider
    prereleases: bool = False
    # the pre-release the catalog has for this server, whether prereleases is on or not
    prerelease_version: str | None = None
    # whether installed_version is a pre-release
    installed_prerelease: bool = False
