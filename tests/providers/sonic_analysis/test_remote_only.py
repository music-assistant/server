"""Tests for Sonic Analysis on a server that can not run its analysis."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import ConfigEntryType, ContentType, MediaType
from music_assistant_models.errors import UnsupportedSystemError
from music_assistant_models.media_items import AudioFormat

from music_assistant.providers import sonic_analysis
from music_assistant.providers.sonic_analysis.remote_only import RemoteOnlySonicAnalysisProvider

HARDWARE_CHECK = "music_assistant.models.audio_analysis_provider.verify_system_meets_requirements"


@pytest.fixture
def mass() -> MagicMock:
    """Return a server with one paired analysis worker."""
    mass = MagicMock()
    mass.streams.audio_analysis.worker_pool.workers = [MagicMock()]
    mass.streams.audio_analysis.get_audio_analysis_version = AsyncMock(return_value=None)
    return mass


@pytest.fixture
def manifest() -> MagicMock:
    """Return the manifest of Sonic Analysis."""
    manifest = MagicMock()
    manifest.domain = "sonic_analysis"
    manifest.name = "Sonic Analysis"
    return manifest


@pytest.fixture
def config() -> MagicMock:
    """Return a provider config with the balanced sampling chosen."""
    values = {"clap_sampling": "balanced"}
    config = MagicMock()
    config.get_value.side_effect = lambda key, *_: values.get(key, "GLOBAL")
    return config


async def test_setup_loads_without_the_model_on_a_host_that_can_not_analyse(
    mass: MagicMock, manifest: MagicMock, config: MagicMock
) -> None:
    """With a worker paired, a host that fails the hardware check loads Sonic Analysis anyway."""
    with (
        patch(HARDWARE_CHECK, side_effect=UnsupportedSystemError("Sonic Analysis needs 4GB")),
        patch(
            "music_assistant.providers.sonic_analysis.import_module_in_thread", new=AsyncMock()
        ) as import_module,
    ):
        provider = await sonic_analysis.setup(mass, manifest, config)

    assert isinstance(provider, RemoteOnlySonicAnalysisProvider)
    assert provider.analyses_locally is False
    assert provider.domain == "sonic_analysis"
    import_module.assert_not_awaited()


async def test_setup_fails_on_a_host_that_can_not_analyse_without_a_worker(
    mass: MagicMock, manifest: MagicMock, config: MagicMock
) -> None:
    """Without a paired worker the hardware check fails the setup."""
    mass.streams.audio_analysis.worker_pool.workers = []

    with (
        patch(HARDWARE_CHECK, side_effect=UnsupportedSystemError("Sonic Analysis needs 4GB")),
        patch(
            "music_assistant.providers.sonic_analysis.import_module_in_thread", new=AsyncMock()
        ) as import_module,
        pytest.raises(UnsupportedSystemError, match="Sonic Analysis needs 4GB"),
    ):
        await sonic_analysis.setup(mass, manifest, config)

    import_module.assert_not_awaited()


async def test_settings_name_the_worker_and_keep_what_it_analyses_with(
    mass: MagicMock, manifest: MagicMock, config: MagicMock
) -> None:
    """The settings tell that a worker analyses, and still offer the sampling it uses."""
    provider = RemoteOnlySonicAnalysisProvider(mass, manifest, config)

    worker_note, sampling = await provider.get_config_entries()

    assert (worker_note.key, worker_note.type) == (
        "analysis_on_worker_only",
        ConfigEntryType.ALERT,
    )
    assert (worker_note.translation_owner, worker_note.translation_params) == (
        "core.streams",
        ["Sonic Analysis"],
    )
    assert (sampling.key, sampling.default_value) == ("clap_sampling", "fast")
    assert [option.value for option in sampling.options] == ["fast", "balanced", "thorough"]


async def test_session_on_a_worker_gets_the_sampling_of_this_server(
    mass: MagicMock, manifest: MagicMock, config: MagicMock
) -> None:
    """A worker analyses a track with the sampling that is set on the server."""
    provider = RemoteOnlySonicAnalysisProvider(mass, manifest, config)
    worker = mass.streams.audio_analysis.worker_pool.take.return_value
    streamdetails = MagicMock()
    streamdetails.media_type = MediaType.TRACK
    streamdetails.duration = 120
    audio_format = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, channels=2)

    assert await provider.start_analysis("session", streamdetails, audio_format)

    worker.join.assert_called_once_with(
        "sonic_analysis", {"clap_sampling": "balanced"}, audio_format, 120
    )
