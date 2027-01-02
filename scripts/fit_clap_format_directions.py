"""
Fit the format directions of the sonic_similarity Character index and ship as .npy.

Lossy encoding moves a CLAP embedding along a few fixed directions. The Character
index (clap_index.py) takes them out of every embedding and query, and reads them
from the file this script writes. Run it when the CLAP model or the audio that
sonic_analysis feeds it changes, or to fit on more music. A changed file makes the
index build itself again from the stored analyses.

For every lossless file in the given folders, an excerpt around the window that
sonic_analysis embeds is encoded to MP3 128 and Vorbis 160 in a temporary folder.
The excerpt and its copies go through the provider's own window embedding, and the
directions are the top right singular vectors of the differences. Fit on many
albums of different kinds of music. Needs ffmpeg with libmp3lame.

The fit sees one kind of input: every excerpt is brought to 44.1 kHz and 16 bit,
and only the first window of a track is embedded (the "fast" setting). The server
feeds the model the source's own sample rate as float, and the Balanced and
Thorough settings average several windows. The directions are not fitted on those.

Usage:
    python scripts/fit_clap_format_directions.py <folder with lossless music> [<folder> ...]
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import soundfile
import soxr

# ruff: noqa: T201
from music_assistant.providers.sonic_analysis.constants import CLAP_SAMPLING_FAST
from music_assistant.providers.sonic_analysis.provider import (
    CLAP_WINDOW_COUNTS,
    CLAP_WINDOW_SECONDS,
    compute_clap_target_starts,
    embed_clap_window,
)
from music_assistant.providers.sonic_analysis.vendored_clap import CLAP
from music_assistant.providers.sonic_similarity.clap_index import FORMAT_DIRECTIONS_PATH

LOSSLESS_SUFFIXES = {".flac", ".wav", ".aiff", ".aif"}
SAMPLE_RATE = 44100
EXCERPT_SECONDS = 20
# audio in front of the window, so an encoder is past its start when the window begins
LEAD_SECONDS = 5


def cut_excerpt(track: Path, folder: Path) -> tuple[Path, int] | None:
    """
    Write an excerpt of a track as 16-bit WAV at 44.1 kHz.

    The excerpt holds the first window sonic_analysis embeds of the track.

    :param track: Lossless audio file.
    :param folder: Folder to write the excerpt in.
    :returns: The excerpt and the first sample of the window in it, or None for a
        track shorter than the excerpt.
    """
    info = soundfile.info(track)
    if info.duration < EXCERPT_SECONDS:
        return None
    window_start = compute_clap_target_starts(
        info.duration, CLAP_WINDOW_COUNTS[CLAP_SAMPLING_FAST], info.samplerate
    )[0]
    lead = min(window_start, LEAD_SECONDS * info.samplerate)
    audio, _ = soundfile.read(
        track,
        start=window_start - lead,
        frames=EXCERPT_SECONDS * info.samplerate,
        dtype="float32",
        always_2d=True,
    )
    if info.samplerate != SAMPLE_RATE:
        audio = soxr.resample(audio, info.samplerate, SAMPLE_RATE, quality="VHQ")
    excerpt = folder / "excerpt.wav"
    soundfile.write(excerpt, audio, SAMPLE_RATE, subtype="PCM_16")
    return excerpt, round(lead * SAMPLE_RATE / info.samplerate)


def encode_copies(excerpt: Path) -> list[Path]:
    """Write the MP3 128 and Vorbis 160 copies of an excerpt next to it."""
    mp3 = excerpt.with_name("copy.mp3")
    subprocess.run(  # noqa: S603
        ["ffmpeg", "-v", "error", "-y", "-i", excerpt, "-c:a", "libmp3lame", "-b:a", "128k", mp3],  # noqa: S607
        check=True,
    )
    vorbis = excerpt.with_name("copy.ogg")
    audio, _ = soundfile.read(excerpt, dtype="float32")
    # libvorbis quality 5 of 10, nominally 160 kbps
    soundfile.write(
        vorbis, audio, SAMPLE_RATE, format="OGG", subtype="VORBIS", compression_level=0.5
    )
    return [mp3, vorbis]


def embed_window(model: Any, audio_file: Path, window_start: int) -> np.ndarray:
    """
    Return the unit-length CLAP embedding of one window of an excerpt or a copy of it.

    :param model: Loaded CLAP model.
    :param audio_file: The excerpt, or a lossy copy of it.
    :param window_start: First sample of the window.
    """
    decoded = audio_file.with_name("decoded.wav")
    subprocess.run(  # noqa: S603
        ["ffmpeg", "-v", "error", "-y", "-i", audio_file, "-c:a", "pcm_s16le", decoded],  # noqa: S607
        check=True,
    )
    audio, _ = soundfile.read(decoded, dtype="float32", always_2d=True)
    window = audio.mean(axis=1)[window_start : window_start + CLAP_WINDOW_SECONDS * SAMPLE_RATE]
    embedding = embed_clap_window(model, window, SAMPLE_RATE)[0].detach().cpu().numpy()
    return np.asarray(embedding / np.linalg.norm(embedding), dtype=np.float64)


def fit_directions(differences: np.ndarray, count: int) -> np.ndarray:
    """
    Return the orthonormal directions that hold most of the differences.

    :param differences: One row per lossy copy: its embedding minus that of its source.
    :param count: Number of directions.
    """
    return np.asarray(np.linalg.svd(differences, full_matrices=False)[2][:count])


def main() -> int:
    """Embed lossless tracks and their lossy copies, fit the directions, write the .npy."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").strip().splitlines()[0])
    parser.add_argument(
        "folders", nargs="+", type=Path, help="folders with lossless music, one folder per album"
    )
    parser.add_argument("--directions", type=int, default=4, help="number of directions to fit")
    parser.add_argument(
        "--output",
        type=Path,
        default=FORMAT_DIRECTIONS_PATH,
        help="file to write the directions to",
    )
    args = parser.parse_args()
    tracks = sorted(
        path
        for folder in args.folders
        for path in folder.rglob("*")
        if path.suffix.lower() in LOSSLESS_SUFFIXES
    )
    print(f"Found {len(tracks)} lossless files")

    print("Loading CLAP model...")
    model = CLAP(version="2023", use_cuda=False, text_enabled=False)

    differences: list[np.ndarray] = []
    albums: set[Path] = set()
    with tempfile.TemporaryDirectory() as folder:
        for number, track in enumerate(tracks, start=1):
            if (cut := cut_excerpt(track, Path(folder))) is not None:
                excerpt, window_start = cut
                source = embed_window(model, excerpt, window_start)
                differences += [
                    embed_window(model, copy, window_start) - source
                    for copy in encode_copies(excerpt)
                ]
                albums.add(track.parent)
            if number % 25 == 0:
                print(f"{number} of {len(tracks)} files done")
    if len(differences) < args.directions:
        print(f"Too few tracks of {EXCERPT_SECONDS} seconds or longer to fit on")
        return 1

    stacked = np.stack(differences)
    directions = fit_directions(stacked, args.directions)
    held = ((stacked @ directions.T) ** 2).sum() / (stacked**2).sum()
    print(f"Fitted on {len(differences) // 2} tracks in {len(albums)} albums")
    print(
        f"The {len(directions)} directions hold {held:.0%} of the difference "
        "between a lossy copy and its source"
    )
    if FORMAT_DIRECTIONS_PATH.exists():
        current = np.load(FORMAT_DIRECTIONS_PATH)
        overlap = np.mean(np.linalg.svd(directions @ current.T, compute_uv=False) ** 2)
        print(f"Overlap with the directions in use: {overlap:.2f} (1 = the same space)")

    with args.output.open("wb") as output:
        np.save(output, directions.astype(np.float32))
    print(f"Wrote {args.output} ({args.output.stat().st_size / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
