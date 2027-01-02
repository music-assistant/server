"""Tests that the indexes follow the stored analysis of a track that is analysed again."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import numpy as np
import pytest
from music_assistant_models.enums import ProviderType

from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.sonic_similarity.clap_index import (
    CLAP_EMBEDDING_DIM,
    ClapIndex,
    remove_format_directions,
)
from music_assistant.providers.sonic_similarity.constants import (
    AA_PROVIDER_DOMAIN,
    ACTION_REBUILD_18DIM,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from music_assistant.providers.sonic_similarity import SonicSimilarityPlugin

PROVIDER = "filesystem_local--test"


@pytest.fixture
async def analysis(mock_mass: MagicMock) -> AsyncGenerator[AudioAnalysisController]:
    """Return a controller with a real analysis database, wired into the mocked server."""
    music_provider = MagicMock(spec=MusicProvider)
    music_provider.is_streaming_provider = False
    music_provider.instance_id = PROVIDER
    mock_mass.get_provider = MagicMock(return_value=music_provider)
    analysis_provider = MagicMock(domain=AA_PROVIDER_DOMAIN, available=True)
    mock_mass.get_providers = MagicMock(
        side_effect=lambda kind: [analysis_provider] if kind == ProviderType.AUDIO_ANALYSIS else []
    )
    streams = MagicMock()
    streams.mass = mock_mass
    controller = AudioAnalysisController(streams)
    await controller.setup_database()
    mock_mass.streams.audio_analysis = controller
    yield controller
    await controller.close_database()


@pytest.fixture
async def start_plugin(
    mock_mass: MagicMock, make_plugin: Callable[..., SonicSimilarityPlugin]
) -> Callable[[], Any]:
    """Return a coroutine function that loads the plugin and its Character index from disk."""

    async def _start() -> SonicSimilarityPlugin:
        plugin = make_plugin(clap_enabled=True)
        plugin._clap_index = ClapIndex(mock_mass, plugin.logger)
        await plugin._clap_index.load()
        await plugin._rebuild_indexes()
        assert plugin._last_rebuild_error == {}
        return plugin

    return _start


@pytest.mark.parametrize("path", ["load", "periodic_refresh", "rebuild_command"])
async def test_character_index_follows_a_track_that_is_analysed_again(
    analysis: AudioAnalysisController, start_plugin: Callable[[], Any], path: str
) -> None:
    """A replaced analysis replaces the fingerprint in the index, and only that one."""
    await _store(analysis, "again", seed=1)
    await _store(analysis, "other", seed=2)
    plugin = await start_plugin()
    _assert_fingerprint(plugin, "again", seed=1)

    await _store(analysis, "again", seed=3, version=2)
    if path == "load":
        await plugin.unload()
        plugin = await start_plugin()
    elif path == "periodic_refresh":
        await plugin._periodic_refresh()
    else:
        await plugin._handle_rebuild_index()

    _assert_fingerprint(plugin, "again", seed=3)
    _assert_fingerprint(plugin, "other", seed=2)
    assert len(plugin._clap_index) == 2


async def test_traits_rebuild_button_does_not_leave_the_character_index_behind(
    analysis: AudioAnalysisController, start_plugin: Callable[[], Any], mock_mass: MagicMock
) -> None:
    """A Traits rebuild between an analysis and the refresh does not hide it from Character."""
    await _store(analysis, "again", seed=1)
    plugin = await start_plugin()
    await _store(analysis, "again", seed=3, version=2)

    await plugin.handle_config_action(ACTION_REBUILD_18DIM)
    await mock_mass.create_task.call_args.args[0]
    await plugin._periodic_refresh()

    _assert_fingerprint(plugin, "again", seed=3)


async def test_replaced_fingerprint_survives_a_restart(
    analysis: AudioAnalysisController, start_plugin: Callable[[], Any]
) -> None:
    """The replaced fingerprint is on disk, so the next start has nothing left to read."""
    await _store(analysis, "again", seed=1)
    plugin = await start_plugin()
    await _store(analysis, "again", seed=3, version=2)
    await plugin._periodic_refresh()
    await plugin.unload()

    read = _spy_on_read_rows(analysis)
    plugin = await start_plugin()

    _assert_fingerprint(plugin, "again", seed=3)
    assert read == []


async def test_only_the_changed_analyses_are_read(
    analysis: AudioAnalysisController, start_plugin: Callable[[], Any]
) -> None:
    """A rebuild reads the fingerprints of new and changed tracks, not those it already has."""
    for seed in range(5):
        await _store(analysis, f"track{seed}", seed=seed)
    plugin = await start_plugin()
    read = _spy_on_read_rows(analysis)

    await plugin._handle_rebuild_index()
    assert read == []

    await _store(analysis, "track3", seed=30, version=2)
    await _store(analysis, "new", seed=31)
    await plugin._handle_rebuild_index()
    assert sorted(read) == ["new", "track3"]


async def test_index_files_without_analysis_ids_are_corrected_on_load(
    analysis: AudioAnalysisController, start_plugin: Callable[[], Any]
) -> None:
    """Index files that hold no analysis ids load, and end up with the stored fingerprints."""
    await _store(analysis, "again", seed=1)
    await _store(analysis, "other", seed=2)
    plugin = await start_plugin()
    keys_path = plugin._clap_index._keys_path
    await plugin.unload()
    entries = json.loads(keys_path.read_text(encoding="utf-8"))
    keys_path.write_text(
        json.dumps({label: entry[:2] for label, entry in entries.items()}), encoding="utf-8"
    )
    await _store(analysis, "again", seed=3, version=2)

    plugin = await start_plugin()

    _assert_fingerprint(plugin, "again", seed=3)
    _assert_fingerprint(plugin, "other", seed=2)
    await plugin.unload()
    read = _spy_on_read_rows(analysis)
    await start_plugin()
    assert read == []


async def test_keys_older_than_the_index_are_corrected_on_load(
    analysis: AudioAnalysisController, start_plugin: Callable[[], Any]
) -> None:
    """A stop between the two file writes of a save is repaired by the next start."""
    await _store(analysis, "again", seed=1)
    plugin = await start_plugin()
    keys_path = plugin._clap_index._keys_path
    await plugin.unload()
    older_keys = keys_path.read_text(encoding="utf-8")
    await _store(analysis, "again", seed=3, version=2)
    await _store(analysis, "new", seed=4)
    plugin = await start_plugin()
    await plugin.unload()
    keys_path.write_text(older_keys, encoding="utf-8")

    plugin = await start_plugin()

    _assert_fingerprint(plugin, "again", seed=3)
    _assert_fingerprint(plugin, "new", seed=4)
    assert len(plugin._clap_index) == 2


async def test_index_with_raw_fingerprints_is_built_again_from_the_stored_analyses(
    analysis: AudioAnalysisController, start_plugin: Callable[[], Any], tmp_path: Path
) -> None:
    """An index that holds the fingerprints as stored is replaced whole, with no analysis changed."""
    from usearch.index import (  # type: ignore[attr-defined]  # noqa: PLC0415
        Index,
        MetricKind,
        ScalarKind,
    )

    await _store(analysis, "one", seed=1)
    await _store(analysis, "two", seed=2)
    plugin = await start_plugin()
    keys_path = plugin._clap_index._keys_path
    index_path = plugin._clap_index._index_path
    await plugin.unload()
    # the same tracks and analysis ids, but with the fingerprints as they are stored
    old_keys_path = tmp_path / "sonic_similarity_clap_keys.json"
    old_index_path = tmp_path / "sonic_similarity_clap.usearch"
    keys_path.rename(old_keys_path)
    index_path.unlink()
    old_index = Index(ndim=CLAP_EMBEDDING_DIM, metric=MetricKind.Cos, dtype=ScalarKind.F16)
    for label, (_, item_id, _) in json.loads(old_keys_path.read_text(encoding="utf-8")).items():
        old_index.add(int(label), _fingerprint({"one": 1, "two": 2}[item_id]))
    old_index.save(str(old_index_path))
    read = _spy_on_read_rows(analysis)

    plugin = await start_plugin()

    assert sorted(read) == ["one", "two"]
    _assert_fingerprint(plugin, "one", seed=1)
    _assert_fingerprint(plugin, "two", seed=2)
    assert len(plugin._clap_index) == 2
    assert not old_index_path.exists()
    assert not old_keys_path.exists()


async def test_track_without_a_stored_analysis_leaves_the_character_index(
    analysis: AudioAnalysisController, start_plugin: Callable[[], Any]
) -> None:
    """A track whose analysis is deleted, or has no fingerprint anymore, is not returned."""
    for seed, item_id in enumerate(("keep", "deleted", "emptied")):
        await _store(analysis, item_id, seed=seed)
    plugin = await start_plugin()
    await analysis.delete_audio_analysis("deleted", PROVIDER)
    await analysis.set_audio_analysis("emptied", PROVIDER, AA_PROVIDER_DOMAIN, AudioAnalysisData())

    await plugin._handle_rebuild_index()

    matches = await plugin._clap_index.search(_fingerprint(1), 10)
    assert [match.item_id for match in matches] == ["keep"]
    await plugin.unload()
    plugin = await start_plugin()
    assert len(plugin._clap_index) == 1


async def test_traits_index_follows_a_track_that_is_analysed_again(
    analysis: AudioAnalysisController, start_plugin: Callable[[], Any]
) -> None:
    """The periodic refresh rebuilds the Traits index when an analysis is replaced."""
    await _store(analysis, "again", seed=1, energy=0.1)
    await _store(analysis, "other", seed=2, energy=0.5)
    plugin = await start_plugin()
    before = plugin._signature_cache[("again", PROVIDER)]

    await _store(analysis, "again", seed=1, energy=0.9, version=2)
    await plugin._periodic_refresh()

    after = plugin._signature_cache[("again", PROVIDER)]
    changed = [(old, new) for old, new in zip(before, after, strict=True) if old != new]
    assert changed == [(0.1, 0.9)]


def _fingerprint(seed: int) -> np.ndarray:
    """Return a deterministic unit-length fingerprint."""
    vec = np.random.default_rng(seed).standard_normal(CLAP_EMBEDDING_DIM).astype(np.float32)
    return vec / np.linalg.norm(vec)


async def _store(
    analysis: AudioAnalysisController,
    item_id: str,
    *,
    seed: int,
    energy: float = 0.5,
    version: int = 1,
) -> None:
    """Store a complete analysis of a track, replacing the one it has."""
    await analysis.set_audio_analysis(
        item_id,
        PROVIDER,
        AA_PROVIDER_DOMAIN,
        AudioAnalysisData(
            bpm=120.0,
            energy=energy,
            danceability=0.5,
            loudness_integrated=-10.0,
            loudness_range=5.0,
            brightness=0.5,
            harmonic_complexity=0.5,
            roughness=0.5,
            rhythmic_regularity=0.5,
            key="C",
            mode="major",
            clap_embedding=_fingerprint(seed).tolist(),
        ),
        analysis_version=version,
    )


def _assert_fingerprint(plugin: Any, item_id: str, *, seed: int) -> None:
    """Assert that the Character index holds the given fingerprint for a track."""
    stored = plugin._clap_index.get_embedding(PROVIDER, item_id)
    assert stored is not None
    np.testing.assert_allclose(
        stored,
        remove_format_directions(_fingerprint(seed)),
        atol=1e-3,
        err_msg=f"unexpected fingerprint for {item_id}",
    )


def _spy_on_read_rows(analysis: AudioAnalysisController) -> list[str]:
    """Return a list that collects the item id of every analysis row read from now on."""
    read: list[str] = []
    iter_rows = analysis.iter_audio_analysis_rows

    async def _spy(*args: Any, **kwargs: Any) -> AsyncGenerator[Any]:
        async for row in iter_rows(*args, **kwargs):
            read.append(row["item_id"])
            yield row

    analysis.iter_audio_analysis_rows = _spy  # type: ignore[method-assign]
    return read
