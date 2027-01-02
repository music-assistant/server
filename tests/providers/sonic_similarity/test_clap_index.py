"""
Smoke tests for the optional 1024-dim CLAP usearch index helper.

Round-trip coverage: deterministic labels, add/contains/get, the format
directions that are taken out of every embedding, and persistence to the
sonic_similarity_clap filename stem under the configured storage_path.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest

from music_assistant.providers.sonic_similarity.clap_index import (
    CLAP_EMBEDDING_DIM,
    ClapIndex,
    derive_label,
    load_format_directions,
    remove_format_directions,
)

if TYPE_CHECKING:
    from types import SimpleNamespace


@pytest.fixture
def logger() -> logging.Logger:
    """Provide a quiet logger for the tests."""
    lg = logging.getLogger("test_clap_index_relocation")
    lg.addHandler(logging.NullHandler())
    return lg


def _make_mass(tmp_path: Path) -> SimpleNamespace:
    """Build a minimal mass stand-in exposing storage_path."""
    from types import SimpleNamespace  # noqa: PLC0415

    return SimpleNamespace(storage_path=str(tmp_path))


def _unit_vec(seed: int) -> np.ndarray:
    """Return a deterministic L2-normalized 1024-dim vector."""
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(CLAP_EMBEDDING_DIM).astype(np.float32)
    return v / np.linalg.norm(v)


def _write_index_files(tmp_path: Path, stem: str, vectors: dict[str, np.ndarray]) -> list[Path]:
    """Write index and keys files under the given stem, holding the vectors as they are."""
    from usearch.index import (  # type: ignore[attr-defined]  # noqa: PLC0415
        Index,
        MetricKind,
        ScalarKind,
    )

    index = Index(ndim=CLAP_EMBEDDING_DIM, metric=MetricKind.Cos, dtype=ScalarKind.F16)
    keys: dict[str, list[Any]] = {}
    for analysis_id, (item_id, vec) in enumerate(vectors.items(), start=1):
        label = derive_label("spotify", item_id)
        index.add(label, vec)
        keys[str(label)] = ["spotify", item_id, analysis_id]
    index_path = tmp_path / f"{stem}.usearch"
    keys_path = tmp_path / f"{stem}_keys.json"
    index.save(str(index_path))
    keys_path.write_text(json.dumps(keys), encoding="utf-8")
    return [index_path, keys_path]


def test_format_directions_are_orthonormal() -> None:
    """Taking the directions out one by one, as the index does, needs them at right angles."""
    directions = load_format_directions()
    assert directions.shape[1:] == (CLAP_EMBEDDING_DIM,)
    np.testing.assert_allclose(directions @ directions.T, np.eye(len(directions)), atol=1e-6)


def test_embedding_loses_what_lies_along_a_format_direction() -> None:
    """Two copies of one track that differ along a format direction end up equal."""
    directions = load_format_directions()
    vec = _unit_vec(1)
    for direction in directions:
        cleaned = remove_format_directions(vec + 3 * direction)
        np.testing.assert_allclose(cleaned @ directions.T, 0, atol=1e-6)
        np.testing.assert_allclose(cleaned, remove_format_directions(vec), atol=1e-6)


def test_embedding_at_right_angles_to_the_format_directions_is_unchanged() -> None:
    """An embedding without any format cue comes back as it went in."""
    directions = load_format_directions()
    # the last column of Q is at right angles to every column before it
    q, _ = np.linalg.qr(np.vstack([directions, _unit_vec(1)]).T)
    vec = q[:, -1].astype(np.float32)
    np.testing.assert_allclose(vec @ directions.T, 0, atol=1e-6)

    np.testing.assert_allclose(remove_format_directions(vec), vec, atol=1e-6)


def test_embedding_without_format_directions_has_unit_length() -> None:
    """The result has length one, whatever the length of the embedding."""
    directions = load_format_directions()
    for vec in (7.5 * _unit_vec(1), 0.01 * _unit_vec(2) + directions[0], _unit_vec(3)):
        assert np.linalg.norm(remove_format_directions(vec)) == pytest.approx(1.0, abs=1e-6)


def test_derive_label_is_deterministic_and_provider_aware() -> None:
    """Same inputs → same label; different providers give different labels."""
    a = derive_label("spotify", "track123")
    b = derive_label("spotify", "track123")
    c = derive_label("tidal", "track123")
    assert a == b
    assert a != c


@pytest.mark.asyncio
async def test_round_trip_persists_under_sonic_similarity_stem(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """add/contains/get_embedding_by_item_id round-trip + file persistence check."""
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()

    vec = _unit_vec(1)
    await idx.add("spotify", "track_xyz", vec)

    assert idx.contains("spotify", "track_xyz")
    result = idx.get_embedding_by_item_id("track_xyz")
    assert result is not None
    prov, stored_vec = result
    assert prov == "spotify"
    assert stored_vec.shape == (CLAP_EMBEDDING_DIM,)

    await idx.save()
    assert sorted(tmp_path.iterdir()) == sorted([idx._index_path, idx._keys_path])
    assert idx._index_path.name.startswith("sonic_similarity_clap_")


@pytest.mark.asyncio
async def test_saved_index_reloads_with_its_embeddings(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """A saved index comes back intact through a fresh instance."""
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()
    vectors = {f"track{n}": _unit_vec(n) for n in range(20)}
    for item_id, vec in vectors.items():
        await idx.add("spotify", item_id, vec)
    await idx.save()

    reloaded = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await reloaded.load()

    assert len(reloaded) == len(vectors)
    for item_id, vec in vectors.items():
        stored = reloaded.get_embedding("spotify", item_id)
        assert stored is not None
        np.testing.assert_allclose(stored, remove_format_directions(vec), atol=1e-3)


@pytest.mark.asyncio
async def test_add_stores_the_embedding_without_the_format_directions(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """What the index holds is the embedding with the format directions taken out."""
    directions = load_format_directions()
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()
    vec = _unit_vec(1) + 3 * directions[1]

    await idx.add("spotify", "track", vec)

    stored = idx.get_embedding("spotify", "track")
    assert stored is not None
    np.testing.assert_allclose(stored @ directions.T, 0, atol=1e-3)
    np.testing.assert_allclose(stored, remove_format_directions(_unit_vec(1)), atol=1e-3)


@pytest.mark.asyncio
async def test_search_ranks_the_same_music_over_the_same_file_format(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """A shared format direction does not bring two tracks closer together."""
    format_cue = 2 * load_format_directions()[0]
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()
    await idx.add("spotify", "seed", _unit_vec(1) + format_cue)
    await idx.add("spotify", "same_music", _unit_vec(1) + 0.3 * _unit_vec(3))
    await idx.add("spotify", "same_format", _unit_vec(2) + format_cue)
    seed = idx.get_embedding("spotify", "seed")
    assert seed is not None

    matches = await idx.search(seed, 3)

    assert [match.item_id for match in matches] == ["seed", "same_music", "same_format"]


@pytest.mark.asyncio
async def test_search_takes_the_format_directions_out_of_the_query(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """A query that was never in the index gets the distances of its format-free self."""
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()
    for seed in range(5):
        await idx.add("spotify", f"track{seed}", _unit_vec(seed))
    query = _unit_vec(0) + 0.5 * _unit_vec(9)

    with_cue = await idx.search(query + 2 * load_format_directions()[0], 5)
    without_cue = await idx.search(query, 5)

    assert [match.item_id for match in with_cue] == [match.item_id for match in without_cue]
    np.testing.assert_allclose(
        [match.distance for match in with_cue],
        [match.distance for match in without_cue],
        atol=1e-3,
    )


@pytest.mark.asyncio
async def test_index_files_with_raw_embeddings_are_not_loaded(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """Embeddings stored with their format directions never end up next to ones without."""
    old_files = _write_index_files(
        tmp_path, "sonic_similarity_clap", {"track1": _unit_vec(1), "track2": _unit_vec(2)}
    )

    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()

    assert len(idx) == 0
    assert not idx.contains("spotify", "track1")
    assert idx.get_analysis_id("spotify", "track1") is None
    assert [path for path in old_files if path.exists()] == []

    await idx.add("spotify", "track1", _unit_vec(1), 1)
    await idx.save()
    assert sorted(tmp_path.iterdir()) == sorted([idx._index_path, idx._keys_path])


@pytest.mark.asyncio
async def test_folder_with_the_name_of_the_index_is_left_alone(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """Only files are removed on load; a folder with the name of an index file stays."""
    folder = tmp_path / "sonic_similarity_clap_backup.usearch"
    folder.mkdir()

    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()
    await idx.add("spotify", "track1", _unit_vec(1))

    assert idx.contains("spotify", "track1")
    assert folder.is_dir()


@pytest.mark.asyncio
async def test_other_files_that_start_with_the_name_of_the_index_are_left_alone(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """Only the kinds of file an index writes are removed on load."""
    _write_index_files(tmp_path, "sonic_similarity_clap", {"track1": _unit_vec(1)})
    old_keys_tmp = tmp_path / "sonic_similarity_clap_keys.json.tmp"
    old_keys_tmp.write_text("{}", encoding="utf-8")
    other_files = [
        tmp_path / "sonic_similarity_clap.usearch.bak",
        tmp_path / "sonic_similarity_clap_notes.txt",
    ]
    for path in other_files:
        path.write_text("kept", encoding="utf-8")

    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()

    assert sorted(tmp_path.iterdir()) == sorted(other_files)


@pytest.mark.asyncio
async def test_get_embedding_by_item_id_missing_returns_none(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """Lookup of an unknown item returns None, not an exception."""
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()
    assert idx.get_embedding_by_item_id("not_in_index") is None


@pytest.mark.asyncio
async def test_get_embedding_o1_lookup_matches_provider(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """get_embedding returns the vector for the right provider and None otherwise."""
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()
    vec = _unit_vec(7)
    await idx.add("spotify", "track_xyz", vec)

    stored = idx.get_embedding("spotify", "track_xyz")
    assert stored is not None
    assert stored.shape == (CLAP_EMBEDDING_DIM,)
    np.testing.assert_allclose(stored, remove_format_directions(vec), atol=1e-3)

    # Same item_id under a different provider derives a different label → miss.
    assert idx.get_embedding("tidal", "track_xyz") is None
    assert idx.get_embedding("spotify", "not_in_index") is None


@pytest.mark.asyncio
async def test_save_does_not_leave_tmp_file_behind(tmp_path: Path, logger: logging.Logger) -> None:
    """The atomic-rename path consumes the .tmp file; nothing lingers after success."""
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()
    await idx.add("spotify", "track1", _unit_vec(1))

    await idx.save()

    assert not idx._keys_path.with_name(idx._keys_path.name + ".tmp").exists()
    assert idx._keys_path.exists()


@pytest.mark.asyncio
async def test_failed_index_save_leaves_the_keys_as_they_were(
    tmp_path: Path,
    logger: logging.Logger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the index save fails, the keys file does not claim the embedding that was not saved."""
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()
    await idx.add("spotify", "track1", _unit_vec(1), 1)
    await idx.save()
    await idx.add("spotify", "track1", _unit_vec(2), 2)

    def _boom() -> Any:
        raise RuntimeError("disk full mid-save")

    monkeypatch.setattr(idx._index, "save", _boom)

    with pytest.raises(RuntimeError, match="disk full"):
        await idx.save()

    reloaded = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await reloaded.load()
    assert reloaded.get_analysis_id("spotify", "track1") == 1
    stored = reloaded.get_embedding("spotify", "track1")
    assert stored is not None
    np.testing.assert_allclose(stored, remove_format_directions(_unit_vec(1)), atol=1e-3)


@pytest.mark.asyncio
async def test_close_waits_for_a_save_whose_task_was_cancelled(
    tmp_path: Path,
    logger: logging.Logger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server shutdown cancels the save task; its worker keeps writing and must finish alone."""
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()
    await idx.add("spotify", "track1", _unit_vec(1))

    real_save = idx._index.save
    in_save = threading.Event()
    release = threading.Event()
    writers_lock = threading.Lock()
    writers = 0

    def _slow_save() -> Any:
        nonlocal writers
        with writers_lock:
            writers += 1
        in_save.set()
        # parked here rather than sleeping, so the assertion below can never
        # be decided by how fast the machine happens to be
        assert release.wait(10), "close() never let the save finish"
        return real_save()

    monkeypatch.setattr(idx._index, "save", _slow_save)

    save_task = asyncio.create_task(idx.save())
    assert await asyncio.to_thread(in_save.wait, 10)
    save_task.cancel()
    with suppress(asyncio.CancelledError):
        await save_task

    # the unload that follows task cancellation on shutdown
    close_task = asyncio.create_task(idx.close())

    # an unguarded close would start writing here; the lock keeps it queued
    # behind the worker still parked above
    deadline = time.monotonic() + 0.25
    while time.monotonic() < deadline and writers < 2:
        await asyncio.sleep(0.01)
    assert writers == 1

    release.set()
    await close_task

    assert "track1" in idx._keys_path.read_text(encoding="utf-8")
    assert idx._index is None


@pytest.mark.asyncio
async def test_lookup_survives_inserts_from_the_rebuild_worker(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """A lookup on the event loop must not break while a rebuild inserts from its thread."""

    class _StubIndex:
        """Stand-in so the insert loop costs the map, not usearch."""

        def __contains__(self, label: int) -> bool:
            return False

        def add(self, label: int, vec: np.ndarray) -> None:
            """Accept the vector and discard it."""

    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    idx._index = _StubIndex()
    idx._reverse = {label: ("spotify", f"track{label}") for label in range(40_000)}

    stop = threading.Event()
    vec = _unit_vec(1)

    def _insert_until_stopped() -> None:
        for label in range(10_000_000, 10_050_000):
            if stop.is_set():
                return
            idx._add_sync(label, vec, "spotify", f"new{label}")

    worker = threading.Thread(target=_insert_until_stopped, daemon=True)
    worker.start()
    try:
        for _ in range(20):
            assert idx.get_embedding_by_item_id("absent_track") is None
    finally:
        stop.set()
        worker.join(timeout=5)


@pytest.mark.asyncio
async def test_add_landing_after_release_leaves_no_phantom_entry(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """An insert that reaches the worker after teardown must not record a key without a vector."""
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    await idx.load()
    await idx.close()

    # the worker an in-flight add() would have reached once the index was released
    applied = idx._add_sync(derive_label("spotify", "late"), _unit_vec(1), "spotify", "late")

    assert applied is False
    assert len(idx) == 0
    assert not idx.contains("spotify", "late")


@pytest.mark.asyncio
async def test_corrupt_index_with_valid_keys_drops_keys_to_avoid_phantom_contains(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """A corrupt .usearch file alongside a valid keys file must clear both, not strand contains()."""
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    keys_path = idx._keys_path
    index_path = idx._index_path
    # Plausible-shaped keys file referencing a label that no index backs.
    stale_label = derive_label("spotify", "phantom_track")
    keys_path.write_text(f'{{"{stale_label}": ["spotify", "phantom_track"]}}', encoding="utf-8")
    # Garbage bytes — usearch.load() will raise.
    index_path.write_bytes(b"not a usearch index")

    await idx.load()

    assert len(idx) == 0
    assert not idx.contains("spotify", "phantom_track")
    assert not keys_path.exists()
    assert not index_path.exists()


@pytest.mark.asyncio
async def test_missing_index_with_orphan_keys_drops_keys_to_avoid_phantom_contains(
    tmp_path: Path, logger: logging.Logger
) -> None:
    """A keys file present without its index is meaningless — must be cleaned up on load."""
    idx = ClapIndex(_make_mass(tmp_path), logger)  # type: ignore[arg-type]
    keys_path = idx._keys_path
    stale_label = derive_label("tidal", "orphan_track")
    keys_path.write_text(f'{{"{stale_label}": ["tidal", "orphan_track"]}}', encoding="utf-8")

    await idx.load()

    assert len(idx) == 0
    assert not idx.contains("tidal", "orphan_track")
    assert not keys_path.exists()
