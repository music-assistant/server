"""Tests for SonicSimilarityPlugin CLAP handler and rebuild methods."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from music_assistant.controllers.streams.audio_analysis import _parse_row
from music_assistant.providers.sonic_similarity import provider as provider_module
from music_assistant.providers.sonic_similarity.clap_index import (
    CLAP_EMBEDDING_DIM,
    ClapIndex,
    load_format_directions,
)
from music_assistant.providers.sonic_similarity.similarity import ScoredCandidate
from tests.providers.sonic_similarity.conftest import make_analysis_row

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any


class TestHandleSimilarClap:
    """Tests for SonicSimilarityPlugin._handle_similar_clap."""

    @pytest.mark.asyncio
    async def test_clap_index_disabled_when_no_index(self, make_plugin: Callable[..., Any]) -> None:
        """Returns clap_index_disabled when no CLAP index attached."""
        plugin = make_plugin(signatures={("spotify", "seed"): [0.0] * 18})
        result = await plugin._handle_similar_clap("any_id")
        assert result["analyzed"] is False
        assert result["reason"] == "clap_index_disabled"
        assert result["seed_track_id"] == "any_id"
        assert result["items"] == []

    @pytest.mark.asyncio
    async def test_seed_not_in_index(self, make_plugin: Callable[..., Any]) -> None:
        """Returns seed_not_in_index when get_embedding_by_item_id returns None."""
        plugin = make_plugin(clap_enabled=True, signatures={("spotify", "seed"): [0.0] * 18})
        result = await plugin._handle_similar_clap("seed")
        assert result["analyzed"] is False
        assert result["reason"] == "seed_not_in_index"
        assert result["items"] == []

    @pytest.mark.asyncio
    async def test_happy_path_excludes_seed(self, make_plugin: Callable[..., Any]) -> None:
        """Returns ranked items, drops the seed and respects limit ordering."""
        plugin = make_plugin(clap_enabled=True, signatures={("spotify", "seed"): [0.0] * 18})
        plugin._clap_index.get_embedding_by_item_id.return_value = (
            "spotify",
            np.zeros(1024, dtype=np.float32),
        )
        plugin._clap_index.search = AsyncMock(
            return_value=[
                ScoredCandidate("seed", "spotify", 0.0),
                ScoredCandidate("other1", "tidal", 0.2),
                ScoredCandidate("other2", "apple", 0.3),
            ]
        )
        result = await plugin._handle_similar_clap("seed", limit=2)
        assert result["analyzed"] is True
        assert result["seed_track_id"] == "seed"
        assert len(result["items"]) == 2
        ids = [item["item_id"] for item in result["items"]]
        assert "seed" not in ids
        assert ids == ["other1", "other2"]
        assert result["items"][0]["provider"] == "tidal"
        assert result["items"][0]["distance"] == 0.2

    @pytest.mark.asyncio
    async def test_respects_limit(self, make_plugin: Callable[..., Any]) -> None:
        """Caps the items list at limit even when search returns many candidates."""
        plugin = make_plugin(clap_enabled=True, signatures={("spotify", "seed"): [0.0] * 18})
        plugin._clap_index.get_embedding_by_item_id.return_value = (
            "spotify",
            np.zeros(1024, dtype=np.float32),
        )
        plugin._clap_index.search = AsyncMock(
            return_value=[
                ScoredCandidate(f"track_{i}", "spotify", float(i) * 0.01) for i in range(10)
            ]
        )
        result = await plugin._handle_similar_clap("seed", limit=3)
        assert result["analyzed"] is True
        assert len(result["items"]) == 3

    @pytest.mark.asyncio
    async def test_same_music_comes_before_the_same_file_format(
        self, make_plugin: Callable[..., Any], mock_mass: MagicMock
    ) -> None:
        """With a real index, a track that sounds alike beats one that only shares the format."""
        plugin = make_plugin(clap_enabled=True)
        plugin._clap_index = ClapIndex(mock_mass, plugin.logger)
        await plugin._clap_index.load()
        format_cue = 2 * load_format_directions()[0]
        await plugin._clap_index.add("spotify", "seed", _music(1) + format_cue)
        await plugin._clap_index.add("tidal", "same_music", _music(1) + 0.3 * _music(3))
        await plugin._clap_index.add("spotify", "same_format", _music(2) + format_cue)

        result = await plugin._handle_similar_clap("seed", seed_provider="spotify")

        assert result["analyzed"] is True
        assert [item["item_id"] for item in result["items"]] == ["same_music", "same_format"]


class TestRebuildClapIndexFromDatabase:
    """Tests for SonicSimilarityPlugin._rebuild_clap_index_from_database."""

    @pytest.mark.asyncio
    async def test_noop_when_clap_index_disabled(
        self, make_plugin: Callable[..., Any], mock_mass: MagicMock
    ) -> None:
        """Early-returns without touching audio_analysis when index disabled."""
        plugin = make_plugin()
        await plugin._rebuild_clap_index_from_database()
        assert mock_mass.streams.audio_analysis.iter_audio_analysis_rows.call_count == 0

    @pytest.mark.asyncio
    async def test_unpacks_only_the_embedding(
        self, make_plugin: Callable[..., Any], mock_mass: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rows are parsed with just the clap_embedding array, not every stored array."""
        requested: list[Any] = []

        def _spy(row: Any, *args: Any, **kwargs: Any) -> Any:
            requested.append(kwargs.get("arrays"))
            return _parse_row(row, *args, **kwargs)

        monkeypatch.setattr(provider_module, "_parse_row", _spy)
        mock_mass._iter_audio_analysis_rows_data = [
            make_analysis_row(item_id="a", clap_embedding=[0.1] * 1024),
        ]
        plugin = make_plugin(clap_enabled=True)

        await plugin._rebuild_clap_index_from_database()

        assert requested == [("clap_embedding",)]
        assert plugin._clap_index.add.await_count == 1

    @pytest.mark.asyncio
    async def test_adds_new_embeddings_and_saves(
        self, make_plugin: Callable[..., Any], mock_mass: MagicMock
    ) -> None:
        """Adds each unique new embedding to the index and persists once."""
        mock_mass._iter_audio_analysis_rows_data = [
            make_analysis_row(item_id="a", provider="spotify", clap_embedding=[0.1] * 1024),
            make_analysis_row(item_id="b", provider="spotify", clap_embedding=[0.2] * 1024),
        ]
        plugin = make_plugin(clap_enabled=True)
        await plugin._rebuild_clap_index_from_database()
        assert plugin._clap_index.add.await_count == 2
        call_args = [call.args for call in plugin._clap_index.add.await_args_list]
        # Each call: (provider, item_id, ndarray)
        assert call_args[0][0] == "spotify"
        assert call_args[0][1] == "a"
        assert isinstance(call_args[0][2], np.ndarray)
        assert call_args[0][2].shape == (1024,)
        assert call_args[1][0] == "spotify"
        assert call_args[1][1] == "b"
        assert isinstance(call_args[1][2], np.ndarray)
        plugin._clap_index.save.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_already_indexed_rows(
        self, make_plugin: Callable[..., Any], mock_mass: MagicMock
    ) -> None:
        """Rows whose id the index already holds for the track are skipped entirely."""
        mock_mass._iter_audio_analysis_rows_data = [
            make_analysis_row(item_id="a", clap_embedding=[0.1] * 1024),
            make_analysis_row(item_id="b", clap_embedding=[0.2] * 1024),
        ]
        plugin = make_plugin(clap_enabled=True)
        plugin._clap_index.get_analysis_id = MagicMock(side_effect=[0, 1])
        await plugin._rebuild_clap_index_from_database()
        plugin._clap_index.add.assert_not_awaited()
        plugin._clap_index.save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_malformed_json(
        self, make_plugin: Callable[..., Any], mock_mass: MagicMock
    ) -> None:
        """A row with a non-JSON header is skipped without crashing."""
        malformed_row = {
            "item_id": "x",
            "provider": "spotify",
            "aa_provider_domain": "sonic_analysis",
            "header": "not-valid-json",
            "payload": b"",
        }
        mock_mass._iter_audio_analysis_rows_data = [malformed_row]
        plugin = make_plugin(clap_enabled=True)
        await plugin._rebuild_clap_index_from_database()
        plugin._clap_index.add.assert_not_awaited()
        plugin._clap_index.save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_row_with_undecodable_header(
        self,
        make_plugin: Callable[..., Any],
        mock_mass: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """
        A row whose header is undecodable bytes is skipped and logged, not raised.

        :param caplog: Pytest log capture fixture.
        """
        corrupt_row = {
            "item_id": "x",
            "provider": "spotify",
            "aa_provider_domain": "sonic_analysis",
            "header": b'{"duration":1\xff\xfe}',
            "payload": b"",
        }
        mock_mass._iter_audio_analysis_rows_data = [
            corrupt_row,
            make_analysis_row(item_id="y", provider="spotify", clap_embedding=[0.1] * 1024),
        ]
        plugin = make_plugin(clap_enabled=True)
        with caplog.at_level(logging.WARNING):
            await plugin._rebuild_clap_index_from_database()
        plugin._clap_index.add.assert_awaited_once()
        call_args = plugin._clap_index.add.await_args.args
        assert call_args[0] == "spotify"
        assert call_args[1] == "y"
        plugin._clap_index.save.assert_awaited_once()
        assert any(
            "Skipping unparsable audio_analysis row" in record.message for record in caplog.records
        )

    @pytest.mark.asyncio
    async def test_skips_rows_missing_clap_embedding(
        self, make_plugin: Callable[..., Any], mock_mass: MagicMock
    ) -> None:
        """Rows without a clap_embedding are skipped."""
        mock_mass._iter_audio_analysis_rows_data = [
            make_analysis_row(item_id="x", clap_embedding=None),
        ]
        plugin = make_plugin(clap_enabled=True)
        await plugin._rebuild_clap_index_from_database()
        plugin._clap_index.add.assert_not_awaited()
        plugin._clap_index.save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_wrong_shape_embedding(
        self, make_plugin: Callable[..., Any], mock_mass: MagicMock
    ) -> None:
        """Rows whose embedding parses but isn't 1024-dim are rejected."""
        mock_mass._iter_audio_analysis_rows_data = [
            make_analysis_row(item_id="x", clap_embedding=[0.1] * 100),
        ]
        plugin = make_plugin(clap_enabled=True)
        await plugin._rebuild_clap_index_from_database()
        plugin._clap_index.add.assert_not_awaited()
        plugin._clap_index.save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dedupes_within_single_rebuild(
        self, make_plugin: Callable[..., Any], mock_mass: MagicMock
    ) -> None:
        """Duplicate (provider, item_id) rows in a single rebuild add at most once."""
        mock_mass._iter_audio_analysis_rows_data = [
            make_analysis_row(item_id="a", provider="spotify", clap_embedding=[0.1] * 1024),
            make_analysis_row(item_id="a", provider="spotify", clap_embedding=[0.1] * 1024),
        ]
        plugin = make_plugin(clap_enabled=True)
        await plugin._rebuild_clap_index_from_database()
        assert plugin._clap_index.add.await_count == 1

    @pytest.mark.asyncio
    async def test_adds_embedding_from_legacy_extra_data_shape(
        self, make_plugin: Callable[..., Any], mock_mass: MagicMock
    ) -> None:
        """A row with the embedding nested under extra_data (pre-typed-field rows) still indexes."""
        mock_mass._iter_audio_analysis_rows_data = [
            make_analysis_row(
                item_id="a", provider="spotify", clap_embedding=[0.1] * 1024, legacy_shape=True
            ),
        ]
        plugin = make_plugin(clap_enabled=True)
        await plugin._rebuild_clap_index_from_database()
        plugin._clap_index.add.assert_awaited_once()
        call_args = plugin._clap_index.add.await_args.args
        assert call_args[0] == "spotify"
        assert call_args[1] == "a"
        assert isinstance(call_args[2], np.ndarray)
        assert call_args[2].shape == (1024,)


def _music(seed: int) -> np.ndarray:
    """Return a deterministic unit-length embedding."""
    vec = np.random.default_rng(seed).standard_normal(CLAP_EMBEDDING_DIM).astype(np.float32)
    return vec / np.linalg.norm(vec)
