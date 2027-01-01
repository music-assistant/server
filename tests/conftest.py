"""Fixtures for testing Music Assistant."""

import asyncio
import gc
import logging
import os
import pathlib
import tempfile
import threading
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, PropertyMock

import pytest
from music_assistant_models import config_entries
from music_assistant_models import helpers as models_helpers

from music_assistant.controllers.cache import CacheController
from music_assistant.controllers.community_catalog import CommunityCatalogController
from music_assistant.controllers.config import ConfigController
from music_assistant.controllers.discovery import DiscoveryController
from music_assistant.controllers.metadata.images import ImageProxyMixin
from music_assistant.controllers.music import MusicController
from music_assistant.controllers.provider_proxy import ProviderProxyController
from music_assistant.controllers.statistics import StatisticsController
from music_assistant.controllers.tasks import TasksController
from music_assistant.controllers.translations import TranslationController
from music_assistant.helpers.aiohttp_client import _get_resolver
from music_assistant.helpers.compare import set_keep_remasters_apart
from music_assistant.mass import MusicAssistant
from music_assistant.testing import full_mass_context
from tests.common import utf8_safe
from tests.distinct_queue_ids import DistinctQueueIdsPlugin

NUMBA_CACHE_DIR = pytest.StashKey[tempfile.TemporaryDirectory[str]]()


def pytest_configure(config: pytest.Config) -> None:
    """
    Give this test process its own numba kernel cache, and start the queue id detectors.

    librosa compiles its numba kernels with ``cache=True`` into a directory shared by
    every process on the machine. numba updates that cache's index non-atomically, so
    xdist workers filling a cold cache can leave an entry pointing at another
    signature's machine code — calling it then segfaults the worker.
    See https://github.com/numba/numba/issues/10128.
    """
    cache_dir = tempfile.TemporaryDirectory(prefix="ma-numba-cache-")
    config.stash[NUMBA_CACHE_DIR] = cache_dir
    # numba reads this once, when it is imported; nothing here imports it that early.
    os.environ["NUMBA_CACHE_DIR"] = cache_dir.name
    # before collection, so a controller made at import is watched too
    config.pluginmanager.register(DistinctQueueIdsPlugin(), "distinct-queue-ids")


def pytest_unconfigure(config: pytest.Config) -> None:
    """Drop this test process's numba kernel cache."""
    if (cache_dir := config.stash.get(NUMBA_CACHE_DIR, None)) is not None:
        cache_dir.cleanup()


@pytest.hookimpl(wrapper=True)
def pytest_report_to_serializable() -> Generator[None, object, object]:
    """
    Make serialized test reports strict-UTF-8 safe for pytest-xdist.

    Lone surrogates in a captured report (e.g. undecodable filesystem paths) kill
    the execnet worker channel. Covers test reports only; other xdist payloads
    (warnings, log-start nodeids) are serialized outside this hook.
    """
    data = yield
    return utf8_safe(data)


@pytest.fixture(autouse=True, scope="module")
def freeze_objects_alive_at_file_start() -> None:
    """Leave the objects that are alive when a test file starts out of garbage collection."""
    # A full collection holds the whole process still while it walks every object it tracks:
    # seconds on a CI runner once a process holds the millions of objects of thousands of
    # tests, inside whatever test runs then. Frozen objects are skipped, but their cycles are
    # not collected either, so this runs per file and not per test: the objects of a test
    # are often still referenced as the next test starts.
    # The models package reaches the config controller of the last server through these
    # callbacks, and a server that is frozen here would never be collected.
    config_entries.ENCRYPT_CALLBACK = None
    config_entries.DECRYPT_CALLBACK = None
    gc.collect()
    gc.freeze()


@pytest.fixture(autouse=True)
def forget_dns_resolvers_of_servers() -> Generator[None]:
    """
    Forget the DNS resolver the HTTP client helper keeps per server.

    The helper keeps it for the life of the process, with the server as key. A test run makes
    thousands of servers, and each one that opened an HTTP session would stay alive, with all
    it holds, until the run ends.
    """
    yield
    _get_resolver.cache_clear()


@pytest.fixture(autouse=True)
def forget_tracebacks_of_error_parameters(request: pytest.FixtureRequest) -> Generator[None]:
    """
    Forget the traceback of an error that a test got as a parameter.

    pytest keeps the parameters of every test until the run ends. An error that was raised
    keeps the frames it went through, and those keep the server of the test alive.
    """
    yield
    if (callspec := getattr(request.node, "callspec", None)) is None:
        return
    for value in callspec.params.values():
        if isinstance(value, BaseException):
            value.__traceback__ = None


@pytest.fixture(autouse=True)
def isolate_models_global_cache() -> Generator[None]:
    """
    Reset the models package's process-global cache between tests.

    A full server boot populates module-level globals in music_assistant_models
    (e.g. ``available_providers``, which drives ``MediaItem.available``). Left in
    place, they leak into later tests in the same pytest process and change item
    availability depending on test ordering. Note that an empty cache falls back
    to permissive defaults, so tests sharing a broader-scoped server instance are
    unaffected by the per-test clear.
    """
    yield
    models_helpers._global_cache.clear()


@pytest.fixture(autouse=True, scope="session")
def keep_hosted_provider_proxy_off() -> Generator[None]:
    """Keep the hosted provider proxy off, so that no test reaches it."""
    # for the whole session: a server shared by a class or module is made before its first test
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("music_assistant.controllers.provider_proxy.controller.PROXY_BASE_URL", "")
        yield


@pytest.fixture(autouse=True)
def isolate_matching_options() -> Generator[None]:
    """
    Reset the library matching options between tests.

    The music controller hands its matching options to the compare helpers as module-level
    state, which a test that turns one on would otherwise leave on for later tests.
    """
    yield
    set_keep_remasters_apart(False)


@pytest.fixture
def keep_remasters_apart() -> None:
    """Turn on the matching option that keeps remastered versions apart."""
    set_keep_remasters_apart(True)


@pytest.fixture(name="caplog")
def caplog_fixture(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """Set log level to debug for tests using the caplog fixture."""
    caplog.set_level(logging.DEBUG)
    return caplog


@pytest.fixture
async def mass(tmp_path: pathlib.Path) -> AsyncGenerator[MusicAssistant]:
    """
    Start a Music Assistant in test mode.

    :param tmp_path: Temporary directory for test data.
    """
    async with full_mass_context(tmp_path) as mass_instance:
        yield mass_instance


@pytest.fixture
async def mass_minimal(tmp_path: pathlib.Path) -> AsyncGenerator[MusicAssistant]:
    """
    Create a minimal Music Assistant instance without starting the full server.

    Only initializes the event loop and config controller.
    Useful for testing individual controllers without the overhead of the webserver.

    :param tmp_path: Temporary directory for test data.
    """
    async with _minimal_mass_context(tmp_path) as mass_instance:
        yield mass_instance


@pytest.fixture
async def music_mass(tmp_path: pathlib.Path) -> AsyncGenerator[MusicAssistant]:
    """
    Create a Music Assistant instance with only library storage and a fresh database.

    :param tmp_path: Temporary directory for test data.
    """
    async with _music_mass_context(tmp_path) as mass_instance:
        yield mass_instance


@pytest.fixture(scope="class")
async def music_mass_class(
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncGenerator[MusicAssistant]:
    """Create a class-scoped Music Assistant instance with only library storage."""
    async with _music_mass_context(tmp_path_factory.mktemp("music_class")) as mass_instance:
        yield mass_instance


@pytest.fixture(scope="module")
async def music_mass_module(
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncGenerator[MusicAssistant]:
    """Create a module-scoped Music Assistant instance with only library storage."""
    async with _music_mass_context(tmp_path_factory.mktemp("music_module")) as mass_instance:
        yield mass_instance


@asynccontextmanager
async def _minimal_mass_context(
    tmp_path: pathlib.Path,
) -> AsyncGenerator[MusicAssistant]:
    """Create a minimal Music Assistant instance for a fixture."""
    storage_path = tmp_path / "data"
    cache_path = tmp_path / "cache"
    storage_path.mkdir(parents=True)
    cache_path.mkdir(parents=True)

    logging.getLogger("aiosqlite").level = logging.INFO

    mass_instance = MusicAssistant(str(storage_path), str(cache_path))
    mass_instance.loop = asyncio.get_running_loop()
    mass_instance.loop_thread_id = threading.get_ident()
    mass_instance.config = ConfigController(mass_instance)
    await mass_instance.config.setup()
    mass_instance.provider_proxy = ProviderProxyController(mass_instance)
    mass_instance.discovery = DiscoveryController(mass_instance)
    mass_instance.cache = CacheController(mass_instance)
    mass_instance.translations = TranslationController(mass_instance)
    mass_instance.community_catalog = CommunityCatalogController(mass_instance)

    try:
        yield mass_instance
    finally:
        await mass_instance.cache.close()
        await mass_instance.config.close()


@asynccontextmanager
async def _music_mass_context(
    tmp_path: pathlib.Path,
) -> AsyncGenerator[MusicAssistant]:
    """Create a minimal Music Assistant instance with a real library database."""
    async with _minimal_mass_context(tmp_path) as mass_instance:
        mass_instance.tasks = TasksController(mass_instance)
        tasks_config = await mass_instance.config.get_core_config(mass_instance.tasks.domain)
        await mass_instance.tasks.setup(tasks_config)

        mass_instance.metadata = MagicMock()
        mass_instance.metadata.schedule_update_metadata = MagicMock()
        mass_instance.metadata.invalidate_image_cache = AsyncMock()
        # MusicBrainz as the real controller finds it: on the providers this server loaded
        type(mass_instance.metadata).musicbrainz = PropertyMock(
            side_effect=lambda: mass_instance.get_provider("musicbrainz")
        )
        # real custom image storage on top of the mocked metadata controller
        image_store = ImageProxyMixin()
        image_store.mass = mass_instance
        image_store.invalidate_image_cache = mass_instance.metadata.invalidate_image_cache  # type: ignore[method-assign]
        mass_instance.metadata.store_custom_image = image_store.store_custom_image
        mass_instance.metadata.delete_custom_image = image_store.delete_custom_image
        mass_instance.metadata.is_custom_image = image_store.is_custom_image
        mass_instance.webserver = MagicMock()
        mass_instance.webserver.auth.list_users = AsyncMock(return_value=[])

        mass_instance.statistics = StatisticsController(mass_instance)
        mass_instance.music = MusicController(mass_instance)
        music_config = await mass_instance.config.get_core_config(mass_instance.music.domain)
        await mass_instance.music.setup(music_config)
        await mass_instance.music.post_setup()
        try:
            yield mass_instance
        finally:
            await mass_instance.tasks.close()
            await mass_instance.music.close()
