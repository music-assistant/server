"""Tests for how the webserver serves the files of the frontend."""

from __future__ import annotations

import gzip
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from aiohttp.test_utils import unused_port

from music_assistant.constants import CONF_BIND_IP, CONF_BIND_PORT
from music_assistant.controllers.webserver.controller import WebserverController

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant.mass import MusicAssistant

CONTROLLER = "music_assistant.controllers.webserver.controller"
SCRIPT = "console.log('hello');" * 100


@pytest.fixture
async def frontend_url(mass_minimal: MusicAssistant, tmp_path: Path) -> AsyncGenerator[str]:
    """
    Yield the address of a running webserver that serves a small built frontend.

    :param mass_minimal: The minimal server to run the webserver on.
    :param tmp_path: The folder that holds the frontend.
    """
    assets = tmp_path / "assets"
    assets.mkdir()
    (tmp_path / "index.html").write_text("<the app>")
    (tmp_path / "sw.js").write_text(SCRIPT)
    (assets / "index-B1x2Y3z4.js").write_text(SCRIPT)
    (assets / "index-B1x2Y3z4.js.gz").write_bytes(gzip.compress(SCRIPT.encode()))
    webserver = WebserverController(mass_minimal)
    mass_minimal.webserver = webserver
    port = unused_port()
    with patch(f"{CONTROLLER}.get_ip_addresses", AsyncMock(return_value={"127.0.0.1"})):
        config = await mass_minimal.config.get_core_config(webserver.domain)
    config.update({CONF_BIND_IP: "127.0.0.1", CONF_BIND_PORT: port})
    try:
        with (
            patch(f"{CONTROLLER}.locate_frontend", return_value=str(tmp_path)),
            patch(
                f"{CONTROLLER}.get_publish_ip_candidates", AsyncMock(return_value=("127.0.0.1",))
            ),
        ):
            await webserver.setup(config)
        yield f"http://127.0.0.1:{port}"
    finally:
        await webserver.close()


@pytest.mark.parametrize(
    ("path", "status", "cache_control"),
    [
        ("/assets/index-B1x2Y3z4.js", 200, "public, max-age=31536000, immutable"),
        # an asset of another version is gone, which must not be remembered
        ("/assets/index-A9w8V7u6.js", 404, None),
        # these keep their name when their content changes
        ("/index.html", 200, "no-cache"),
        ("/sw.js", 200, "no-cache"),
    ],
)
async def test_only_assets_are_kept_by_the_browser(
    frontend_url: str, path: str, status: int, cache_control: str | None
) -> None:
    """The browser keeps the assets, and checks every other file for a newer version."""
    async with aiohttp.ClientSession() as session, session.get(f"{frontend_url}{path}") as response:
        assert response.status == status
        assert response.headers.get("Cache-Control") == cache_control


@pytest.mark.parametrize(
    ("accept_encoding", "content_encoding"), [("gzip, deflate", "gzip"), ("identity", None)]
)
async def test_the_compressed_copy_of_an_asset_is_sent_when_accepted(
    frontend_url: str, accept_encoding: str, content_encoding: str | None
) -> None:
    """A browser that accepts gzip gets the copy the frontend ships compressed."""
    async with (
        aiohttp.ClientSession() as session,
        session.get(
            f"{frontend_url}/assets/index-B1x2Y3z4.js",
            headers={"Accept-Encoding": accept_encoding},
        ) as response,
    ):
        assert response.headers.get("Content-Encoding") == content_encoding
        assert response.headers["Content-Type"].startswith("text/javascript")
        assert await response.text() == SCRIPT
