"""Tests for Smart Fades on a server that can not run its analysis."""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import UnsupportedSystemError

from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
from music_assistant.providers import smart_fades
from music_assistant.providers.smart_fades.remote_only import RemoteOnlySmartFadesProvider

HARDWARE_CHECK = "music_assistant.models.audio_analysis_provider.verify_system_meets_requirements"


@pytest.fixture
def mass() -> MagicMock:
    """Return a server with one paired analysis worker."""
    mass = MagicMock()
    mass.streams.audio_analysis.worker_pool.workers = [MagicMock()]
    return mass


@pytest.fixture
def manifest() -> MagicMock:
    """Return the manifest of Smart Fades."""
    manifest = MagicMock()
    manifest.domain = "smart_fades"
    manifest.name = "Smart Fades"
    return manifest


@pytest.fixture
def config() -> MagicMock:
    """Return a provider config without values of its own."""
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    return config


@pytest.fixture
def import_module() -> Generator[AsyncMock]:
    """Return the import of the provider module, which pulls in the model libraries."""
    with patch(
        "music_assistant.providers.smart_fades.import_module_in_thread", new=AsyncMock()
    ) as import_module:
        yield import_module


async def test_setup_loads_without_the_models_on_a_host_that_can_not_analyse(
    mass: MagicMock, manifest: MagicMock, config: MagicMock, import_module: AsyncMock
) -> None:
    """With a worker paired, a host that fails the hardware check loads Smart Fades anyway."""
    with patch(HARDWARE_CHECK, side_effect=UnsupportedSystemError("Smart Fades needs 4GB")):
        provider = await smart_fades.setup(mass, manifest, config)

    assert isinstance(provider, RemoteOnlySmartFadesProvider)
    assert provider.analyses_locally is False
    assert provider.domain == "smart_fades"
    import_module.assert_not_awaited()


async def test_setup_fails_on_a_host_that_can_not_analyse_without_a_worker(
    mass: MagicMock, manifest: MagicMock, config: MagicMock, import_module: AsyncMock
) -> None:
    """Without a paired worker the hardware check fails the setup."""
    mass.streams.audio_analysis.worker_pool.workers = []

    with (
        patch(HARDWARE_CHECK, side_effect=UnsupportedSystemError("Smart Fades needs 4GB")),
        pytest.raises(UnsupportedSystemError, match="Smart Fades needs 4GB"),
    ):
        await smart_fades.setup(mass, manifest, config)

    import_module.assert_not_awaited()


async def test_automatic_setup_stays_refused_with_a_worker_paired(
    mass: MagicMock, manifest: MagicMock, config: MagicMock, import_module: AsyncMock
) -> None:
    """A paired worker does not enable Smart Fades by itself below the recommended hardware."""
    with (
        patch("music_assistant.helpers.util.get_total_system_memory", return_value=3.8),
        patch("music_assistant.helpers.util.os.process_cpu_count", return_value=4),
        patch(HARDWARE_CHECK) as hardware_check,
        pytest.raises(UnsupportedSystemError, match="not enabled automatically"),
    ):
        await smart_fades.setup(mass, manifest, config, auto_setup=True)

    hardware_check.assert_not_awaited()
    import_module.assert_not_awaited()


@pytest.mark.parametrize("uses_analysis", [True, False], ids=["analysis-used", "minimal-buffer"])
async def test_settings_tell_what_this_server_does_with_the_analysis(
    mass: MagicMock, manifest: MagicMock, config: MagicMock, uses_analysis: bool
) -> None:
    """The settings name the worker, and tell where smart crossfade does not use the analysis."""
    mass.streams.smart_fades_use_analysis = uses_analysis
    provider = RemoteOnlySmartFadesProvider(mass, manifest, config, set())

    worker_note, crossfade_note = await provider.get_config_entries()

    assert (worker_note.key, worker_note.type) == (
        "analysis_on_worker_only",
        ConfigEntryType.ALERT,
    )
    assert (worker_note.translation_owner, worker_note.translation_params) == (
        "core.streams",
        ["Smart Fades"],
    )
    assert not worker_note.hidden
    assert (crossfade_note.key, crossfade_note.type) == (
        "analysis_not_used_for_crossfade",
        ConfigEntryType.ALERT,
    )
    assert crossfade_note.hidden is uses_analysis


async def test_smart_crossfade_counts_the_provider_without_models_as_loaded(
    mass: MagicMock, manifest: MagicMock, config: MagicMock
) -> None:
    """Smart crossfade sees Smart Fades as loaded when a worker analyses for it."""
    streams = MagicMock()
    streams.mass = mass
    controller = AudioAnalysisController(streams)
    controller._database_ready = True
    assert controller.smart_fades_provider_available is False
    provider = RemoteOnlySmartFadesProvider(mass, manifest, config, set())
    provider.available = True
    mass.get_providers.return_value = [provider]

    assert controller.smart_fades_provider_available is True
