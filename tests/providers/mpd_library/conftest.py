"""
Fixtures for testing the MPD Library provider against a real MPD.

Each test that needs one gets its own MPD, started on a copy of a small generated music
directory. The tests are skipped when MPD (or ffmpeg, which makes the music) is not installed.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from mpd.asyncio import MPDClient

from music_assistant.providers.mpd_library.constants import (
    ACCESS_LOCAL,
    CONF_AUDIO_ACCESS,
    CONF_HOST,
    CONF_MUSIC_DIRECTORY,
)
from tests.integration.conftest import e2e_mass  # noqa: F401 - fixture used by the tests

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.mpd_library.provider import MPDLibraryProvider

MBID_ALBUM = "3b2d3a1c-3d4e-4f50-8a6b-7c8d9e0f1a2b"

# song uri -> ffmpeg metadata; awkward names on purpose
SONGS: dict[str, dict[str, str]] = {
    "Art'ist/Al bum/01.flac": {
        "title": "Song #1",
        "artist": "Art'ist",
        "album_artist": "Art'ist",
        "album": "Al bum",
        "track": "1/2",
        "date": "2001",
        "genre": "Rock",
        "MUSICBRAINZ_ALBUMID": MBID_ALBUM,
    },
    "Art'ist/Al bum/02.flac": {
        "title": "Second",
        "artist": "Art'ist feat. Guest",
        "album_artist": "Art'ist",
        "album": "Al bum",
        "track": "2",
        "date": "2001",
    },
    'We"ird\\Name/x y.mp3': {
        "title": "Wéird",
        "artist": 'Back\\slash "Quote"',
        "album": 'Odd "Album"',
    },
    "Pictures/embedded.mp3": {"title": "Embedded", "artist": "Painter"},
    "Other/untagged.mp3": {},
}
COVER = "Art'ist/Al bum/cover.jpg"


@dataclass
class MPDServer:
    """A running MPD with a music directory of its own."""

    music_directory: Path
    socket_path: Path
    port: int
    config: Path
    password: str | None = None
    process: asyncio.subprocess.Process | None = None

    async def start(self) -> None:
        """Start MPD and wait until it has read the music directory."""
        self.process = await asyncio.create_subprocess_exec(
            "mpd",
            "--no-daemon",
            "--stderr",
            str(self.config),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        for _ in range(200):
            with contextlib.suppress(OSError):
                await self.command("ping")
                break
            await asyncio.sleep(0.05)
        else:
            raise TimeoutError("MPD did not start")
        # MPD reads the music directory on its first start, which takes a moment to begin
        for _ in range(200):
            if int((await self.command("stats"))["songs"]):
                break
            await asyncio.sleep(0.05)
        await self.wait_until_updated()

    async def stop(self) -> None:
        """Stop MPD."""
        if self.process is None:
            return
        with contextlib.suppress(ProcessLookupError):
            self.process.terminate()
        await self.process.wait()
        self.process = None

    async def command(self, name: str, *args: Any) -> Any:
        """
        Send one command to the server on a connection of its own.

        :param name: The python-mpd2 name of the command.
        :param args: Its arguments.
        """
        client = MPDClient()
        await client.connect(str(self.socket_path))
        try:
            if self.password:
                await client.password(self.password)
            return await getattr(client, name)(*args)
        finally:
            client.disconnect()

    async def update(self) -> None:
        """Let MPD read the music directory again and wait until it is done."""
        await self.command("update")
        await self.wait_until_updated()

    async def wait_until_updated(self) -> None:
        """Wait until MPD is not reading the music directory."""
        for _ in range(200):
            if "updating_db" not in await self.command("status"):
                return
            await asyncio.sleep(0.05)
        raise TimeoutError("MPD did not finish its database update")


@pytest.fixture(scope="session")
def music_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """
    Return a music directory of tiny generated songs, made once per test run.

    Without MPD or ffmpeg the tests are skipped, except in CI, which installs both: there a
    missing one fails the tests, so they can not be skipped unnoticed.
    """
    for program in ("mpd", "ffmpeg"):
        if shutil.which(program) is None:
            if os.environ.get("CI"):
                pytest.fail(f"{program} is not installed")
            pytest.skip(f"{program} is not installed")
    root = tmp_path_factory.mktemp("mpd_music")
    cover = root / COVER
    cover.parent.mkdir(parents=True)
    _ffmpeg("-f", "lavfi", "-i", "color=red:s=8x8", "-frames:v", "1", str(cover))
    for index, (uri, tags) in enumerate(SONGS.items()):
        target = root / uri
        target.parent.mkdir(parents=True, exist_ok=True)
        args = ["-f", "lavfi", "-i", f"sine=frequency={440 + 110 * index}:duration=1"]
        if uri == "Pictures/embedded.mp3":
            args += ["-i", str(cover), "-map", "0", "-map", "1", "-c:v", "copy"]
            args += ["-disposition:v", "attached_pic", "-id3v2_version", "3"]
        for key, value in tags.items():
            args += ["-metadata", f"{key}={value}"]
        _ffmpeg(*args, str(target))
    return root


@pytest.fixture
async def mpd_server(
    request: pytest.FixtureRequest, music_template: Path, tmp_path: Path
) -> AsyncGenerator[MPDServer]:
    """
    Start an MPD on a copy of the generated music directory.

    Parametrize it indirectly with {"password": ...} for a server that needs a password.

    :param request: The request of the fixture, with its parameter.
    :param music_template: The generated music directory.
    :param tmp_path: Temporary directory for the server's files.
    """
    password = getattr(request, "param", {}).get("password")
    root = tmp_path / "mpd"
    music_directory = root / "music"
    shutil.copytree(music_template, music_directory)
    (root / "playlists").mkdir()
    socket_path = root / "socket"
    port = _free_port()
    config = root / "mpd.conf"
    config.write_text(
        f'music_directory "{music_directory}"\n'
        f'playlist_directory "{root / "playlists"}"\n'
        f'db_file "{root / "db"}"\n'
        f'state_file "{root / "state"}"\n'
        f'bind_to_address "{socket_path}"\n'
        'bind_to_address "127.0.0.1"\n'
        f'port "{port}"\n'
        'zeroconf_enabled "no"\n'
        'audio_output {\n type "null"\n name "null"\n}\n'
    )
    if password:
        with config.open("a") as config_file:
            config_file.write(
                f'password "{password}@read,add,control,admin"\n'
                'default_permissions ""\n'
                'local_permissions ""\n'
            )
    server = MPDServer(music_directory, socket_path, port, config, password)
    try:
        await server.start()
        yield server
    finally:
        await server.stop()


@pytest.fixture
async def provider(e2e_mass: MusicAssistant, mpd_server: MPDServer) -> MPDLibraryProvider:  # noqa: F811
    """
    Set up the provider against the MPD of the test, reading the audio from its folder.

    :param e2e_mass: A running Music Assistant.
    :param mpd_server: The MPD of the test.
    """
    return await add_provider(
        e2e_mass,
        {
            CONF_HOST: str(mpd_server.socket_path),
            CONF_AUDIO_ACCESS: ACCESS_LOCAL,
            CONF_MUSIC_DIRECTORY: str(mpd_server.music_directory),
        },
    )


async def add_provider(mass: MusicAssistant, setup_data: dict[str, Any]) -> MPDLibraryProvider:
    """
    Create an instance of the provider with the values its setup flow collects.

    :param mass: A running Music Assistant.
    :param setup_data: The values of the setup flow.
    """
    config = await mass.config._create_provider_instance("mpd_library", {}, setup_data)
    prov = mass.get_provider(config.instance_id)
    assert prov is not None
    return prov  # type: ignore[return-value]


def _ffmpeg(*args: str) -> None:
    """
    Run ffmpeg quietly, overwriting its output.

    :param args: The arguments of ffmpeg.
    """
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *args], check=True)  # noqa: S603, S607


def _free_port() -> int:
    """Return a TCP port on localhost that is free right now."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
