"""
Tests for the audio of a provider, which is closed to community providers (AudioStreamMixin).

What counts is the module that makes the call and the tier of the provider it is part of. So
the providers here are packages on disk that are registered and imported as the server does it.
"""

from __future__ import annotations

import json
import logging
import sys
from contextlib import suppress
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType, ProviderTier
from music_assistant_models.errors import ProviderPermissionDenied
from music_assistant_models.media_items import ProviderMapping, Track

from music_assistant import providers as providers_package
from music_assistant.helpers.util import load_provider_module, purge_provider_modules
from music_assistant.mass import _PROVIDER_FOLDERS
from music_assistant.models import media_capabilities
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.plugin import PluginProvider
from music_assistant.providers.filesystem_cloud.base import CloudFileSystemProvider
from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from music_assistant.providers.webdav.provider import WebDAVFileSystemProvider
from tests.providers.filesystem_local.conftest import make_provider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from pathlib import Path

    from music_assistant.mass import MusicAssistant

# the provider that is asked for its audio
SOURCE = '''
from music_assistant.helpers.throttle_retry import ThrottlerManager, throttle_with_retries
from music_assistant.models.music_provider import MusicProvider


class SourceProvider(MusicProvider):
    async def get_stream_details(self, item_id, media_type):
        return f"details of {item_id}"

    async def get_audio_stream(self, streamdetails, seek_position=0):
        yield f"audio of {streamdetails}"

    async def own_details(self):
        return await self.get_stream_details("song", None)

    async def own_audio(self):
        return [chunk async for chunk in self.get_audio_stream("song")]


class ThrottledProvider(SourceProvider):
    throttler = ThrottlerManager(rate_limit=100)

    @throttle_with_retries
    async def get_stream_details(self, item_id, media_type):
        return f"details of {item_id}"


class Renderer:
    """Renders audio for a provider, without being one."""

    async def get_stream_details(self, item_id, media_type):
        return f"details of {item_id}"

    async def get_audio_stream(self, streamdetails, seek_position=0):
        yield f"audio of {streamdetails}"


class RenderingProvider(Renderer, MusicProvider):
    pass
'''

# a provider that asks for it, which is the same code in every package that has it
BORROWER = '''
from music_assistant.providers.lock_source import SourceProvider


class ExtendedProvider(SourceProvider):
    """Builds on the other provider."""

    async def get_stream_details(self, item_id, media_type):
        return "extended " + await super().get_stream_details(item_id, media_type)

    async def get_audio_stream(self, streamdetails, seek_position=0):
        async for chunk in super().get_audio_stream(streamdetails, seek_position):
            yield "extended " + chunk
'''
BORROWER_HELPERS = """
import asyncio


async def details(provider):
    return await provider.get_stream_details("song", None)


async def audio(provider):
    return [chunk async for chunk in provider.get_audio_stream("song")]


async def details_in_a_task(provider):
    return await asyncio.create_task(provider.get_stream_details("song", None))


async def audio_in_a_task(provider):
    return await asyncio.create_task(audio(provider))
"""


class _Package(NamedTuple):
    """A provider package to load."""

    name: str
    tier: ProviderTier
    files: dict[str, str]


BORROWER_FILES = {"__init__.py": BORROWER, "helpers.py": BORROWER_HELPERS}
PACKAGES = {
    "lock_source": _Package("Lock Source", ProviderTier.CORE, {"__init__.py": SOURCE}),
    "lock_shipped": _Package("Shipped Borrower", ProviderTier.CORE, BORROWER_FILES),
    "lock_community": _Package("First Borrower", ProviderTier.COMMUNITY, BORROWER_FILES),
    "lock_other": _Package("Second Borrower", ProviderTier.COMMUNITY, BORROWER_FILES),
}

# the functions of a borrower, and what they return for a provider that answers them
DETAILS = "details of song"
AUDIO = "audio of song"
ANSWERS: dict[str, str | list[str]] = {
    "details": DETAILS,
    "audio": [AUDIO],
    "details_in_a_task": DETAILS,
    "audio_in_a_task": [AUDIO],
}


class _Providers:
    """The loaded provider packages."""

    def __init__(self, mass: MusicAssistant) -> None:
        self._mass = mass

    def build(self, package: str, class_name: str = "SourceProvider") -> Any:
        """Return an instance of a provider class in one of the packages."""
        config = MagicMock(instance_id=f"{package}--1")
        config.get_value.return_value = "GLOBAL"
        manifest = self._mass.get_provider_manifest(package)
        return self.provider_class(package, class_name)(self._mass, manifest, config)

    def provider_class(self, package: str, class_name: str = "SourceProvider") -> Any:
        """Return a provider class in one of the packages."""
        return getattr(sys.modules[f"music_assistant.providers.{package}"], class_name)

    def ask(self, package: str, function: str) -> Callable[[Any], Awaitable[Any]]:
        """Return a function of a borrower, which asks the provider it is given for its audio."""
        helpers = sys.modules[f"music_assistant.providers.{package}.helpers"]
        return cast("Callable[[Any], Awaitable[Any]]", getattr(helpers, function))


@pytest.fixture
async def providers(
    mass_minimal: MusicAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[_Providers]:
    """Load the provider packages; only what this adds to the imported modules is undone."""
    monkeypatch.setattr(_PROVIDER_FOLDERS, "_folders", {})
    monkeypatch.setattr(media_capabilities, "_logged_refusals", set())
    original_path = list(providers_package.__path__)
    location = tmp_path / "lock_providers"
    mass_minimal.add_provider_location(str(location))
    try:
        for domain, package in PACKAGES.items():
            folder = location / domain
            folder.mkdir(parents=True)
            for file_name, code in package.files.items():
                (folder / file_name).write_text(code)
            manifest_values = {
                "type": "music",
                "domain": domain,
                "name": package.name,
                "description": "test provider",
                "codeowners": [],
            }
            (folder / "manifest.json").write_text(json.dumps(manifest_values))
            manifest = await mass_minimal.register_provider_manifest(str(folder), package.tier)
            await load_provider_module(manifest)
            if "helpers.py" in package.files:
                __import__(f"music_assistant.providers.{domain}.helpers")
        yield _Providers(mass_minimal)
    finally:
        providers_package.__path__[:] = original_path
        for domain in PACKAGES:
            purge_provider_modules(domain)


@pytest.mark.parametrize("function", ANSWERS)
async def test_only_a_community_provider_is_refused(providers: _Providers, function: str) -> None:
    """The same code gets the audio as part of the server and is refused from the community."""
    provider = providers.build("lock_source")

    assert await providers.ask("lock_shipped", function)(provider) == ANSWERS[function]
    with pytest.raises(ProviderPermissionDenied) as err:
        await providers.ask("lock_community", function)(provider)

    # it tells who asked whom, and what to use instead
    assert "First Borrower" in str(err.value)
    assert "Lock Source" in str(err.value)
    assert "mass.streams.get_item_stream()" in str(err.value)


async def test_every_provider_that_asks_is_logged_once(
    providers: _Providers, caplog: pytest.LogCaptureFixture
) -> None:
    """A maker finds the refusal in the log, also when their code hides every error."""
    provider = providers.build("lock_source")

    for package in ("lock_community", "lock_other", "lock_community"):
        for function in ANSWERS:
            with suppress(Exception):
                await providers.ask(package, function)(provider)

    errors = [record.message for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 2
    for name, error in zip(("First Borrower", "Second Borrower"), errors, strict=True):
        assert name in error
        assert "mass.streams.get_item_stream()" in error


@pytest.mark.parametrize(
    ("class_name", "details", "audio"),
    [
        ("ExtendedProvider", f"extended {DETAILS}", f"extended {AUDIO}"),
        # the class of the other provider as it is, which the borrower imports
        ("SourceProvider", DETAILS, AUDIO),
    ],
)
async def test_a_community_provider_gets_its_own_audio(
    providers: _Providers, class_name: str, details: str, audio: str
) -> None:
    """Its own code may ask it, also where its class builds on that of another provider."""
    provider = providers.build("lock_community", class_name)

    for function in ANSWERS:
        answer = await providers.ask("lock_community", function)(provider)
        assert answer == (details if "details" in function else [audio])
        # to another community provider it is closed like any provider
        with pytest.raises(ProviderPermissionDenied, match=r"Second Borrower .* First Borrower"):
            await providers.ask("lock_other", function)(provider)


async def test_the_class_a_community_provider_extends_gets_its_audio(
    providers: _Providers,
) -> None:
    """The code of the base class reaches the methods that the community provider overrides."""
    provider = providers.build("lock_community", "ExtendedProvider")

    assert await provider.own_details() == f"extended {DETAILS}"
    assert await provider.own_audio() == [f"extended {AUDIO}"]


async def test_the_server_and_a_provider_itself_cost_no_lookup(providers: _Providers) -> None:
    """Code that asks no other provider gets the audio without a look at the manifests."""
    provider = providers.build("lock_community")
    provider.mass = MagicMock()

    # this module is no part of a provider, like the code of the server
    assert await provider.get_stream_details("song", MediaType.TRACK) == DETAILS
    assert [chunk async for chunk in provider.get_audio_stream("song")] == [AUDIO]
    for function, answer in ANSWERS.items():
        assert await providers.ask("lock_community", function)(provider) == answer

    assert provider.mass.mock_calls == []


async def test_the_server_can_run_a_closed_method_as_a_task(
    providers: _Providers, mass_minimal: MusicAssistant
) -> None:
    """The method still counts as a coroutine function, which is what makes a task of it."""
    provider = providers.build("lock_source")

    task = mass_minimal.create_task(provider.get_stream_details, "song", MediaType.TRACK)

    assert await task == DETAILS


@pytest.mark.parametrize("class_name", ["ThrottledProvider", "RenderingProvider"])
async def test_a_decorated_or_mixed_in_method_is_closed_too(
    providers: _Providers, class_name: str
) -> None:
    """The methods are closed however the class of the provider comes by them."""
    provider = providers.build("lock_source", class_name)

    for function, answer in ANSWERS.items():
        assert await providers.ask("lock_shipped", function)(provider) == answer
        with pytest.raises(ProviderPermissionDenied):
            await providers.ask("lock_community", function)(provider)


@pytest.mark.parametrize(
    "parts",
    [{}, {"mass": MagicMock()}, {"mass": MagicMock(), "manifest": MagicMock()}],
    ids=["nothing", "server", "server and manifest"],
)
async def test_a_provider_that_a_test_builds_answers_anyone(
    providers: _Providers, parts: dict[str, MagicMock]
) -> None:
    """A provider without its server and manifest, or with mocks of them, is not closed."""
    provider = object.__new__(providers.provider_class("lock_source"))
    vars(provider).update(parts)

    for function, answer in ANSWERS.items():
        assert await providers.ask("lock_community", function)(provider) == answer


async def test_a_community_provider_may_ask_for_the_users_own_files(
    providers: _Providers, mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """The Local files provider tells a community provider where a file is, to copy it."""
    (tmp_path / "song").write_bytes(b"audio")
    files = make_provider(mass_minimal, tmp_path)
    mapping = ProviderMapping(
        item_id="song", provider_domain=files.domain, provider_instance=files.instance_id
    )
    track = Track(item_id="1", provider="library", name="Song", provider_mappings={mapping})
    mass_minimal.music = MagicMock()
    mass_minimal.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=track)

    details = await providers.ask("lock_community", "details")(files)

    assert details.path == str(tmp_path / "song")


@pytest.mark.parametrize(
    ("provider_cls", "allowed"),
    [
        (MusicProvider, False),
        (PluginProvider, False),
        (LocalFileSystemProvider, True),
        (WebDAVFileSystemProvider, True),
        (CloudFileSystemProvider, True),
    ],
)
def test_only_the_users_own_files_may_be_copied(
    provider_cls: type[MusicProvider | PluginProvider], allowed: bool
) -> None:
    """The providers that read the user's own files allow a copy of them, no other does."""
    assert object.__new__(provider_cls).allow_file_download is allowed
