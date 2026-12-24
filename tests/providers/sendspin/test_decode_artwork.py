"""Tests for Sendspin artwork decoding resilience."""

from __future__ import annotations

import logging
import struct
import zlib
from io import BytesIO
from types import SimpleNamespace
from typing import cast

from PIL import Image, PngImagePlugin

from music_assistant.providers.sendspin.player import SendspinPlayer


def _fake_player() -> SendspinPlayer:
    return cast("SendspinPlayer", SimpleNamespace(logger=logging.getLogger("test")))


def _png_bytes(size: tuple[int, int] = (4, 4)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, (1, 2, 3)).save(buf, "PNG")
    return buf.getvalue()


async def test_decode_artwork_valid_image() -> None:
    """A valid raster image decodes to a Pillow image."""
    img = await SendspinPlayer._decode_artwork(_fake_player(), _png_bytes())
    assert img is not None
    assert img.size == (4, 4)


async def test_decode_artwork_returns_none_for_unidentifiable() -> None:
    """SVG / arbitrary / empty bytes return None instead of raising."""
    assert await SendspinPlayer._decode_artwork(_fake_player(), b"<svg></svg>") is None
    assert await SendspinPlayer._decode_artwork(_fake_player(), b"") is None


async def test_decode_artwork_returns_none_for_truncated_image() -> None:
    """Truncated data opens lazily but fails on decode; it must be caught, not raised."""
    full = _png_bytes((64, 64))
    truncated = full[: len(full) // 2]
    assert await SendspinPlayer._decode_artwork(_fake_player(), truncated) is None


async def test_decode_artwork_returns_none_for_oversized_png_chunk() -> None:
    """A PNG whose ICC profile inflates past Pillow's limit returns None instead of raising."""
    png = _png_bytes()
    profile = b"icc\0\0" + zlib.compress(b"\0" * (PngImagePlugin.MAX_TEXT_CHUNK + 1))
    iccp = struct.pack(">I", len(profile)) + b"iCCP" + profile
    iccp += struct.pack(">I", zlib.crc32(b"iCCP" + profile))
    # the chunk goes right after the 8-byte signature and the 25-byte IHDR chunk
    assert await SendspinPlayer._decode_artwork(_fake_player(), png[:33] + iccp + png[33:]) is None
