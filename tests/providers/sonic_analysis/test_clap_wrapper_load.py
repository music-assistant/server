"""Tests for how the vendored CLAP wrapper loads its checkpoint."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import torch

import music_assistant.providers.sonic_analysis.vendored_clap.clap_wrapper as cw_module


def test_checkpoint_is_loaded_memory_mapped(tmp_path: Path) -> None:
    """The wrapper loads its checkpoint memory-mapped and hands its weights to the model."""
    checkpoint = tmp_path / "checkpoint.pth"
    weights = {"audio_encoder.weight": torch.arange(4.0)}
    torch.save({"model": weights}, checkpoint)

    with (
        patch.object(cw_module, "CLAP") as clap_cls,
        patch.object(cw_module.torch, "load", wraps=torch.load) as load,
    ):
        cw_module.CLAPWrapper(model_fp=checkpoint, text_enabled=False)

    assert load.call_args.kwargs.get("mmap") is True
    loaded = clap_cls.return_value.load_state_dict.call_args.args[0]
    assert torch.equal(loaded["audio_encoder.weight"], weights["audio_encoder.weight"])
