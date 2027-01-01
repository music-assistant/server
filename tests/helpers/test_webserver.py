"""Tests for the base webserver."""

import gzip
import logging
from collections.abc import AsyncGenerator

import aiohttp
import pytest
from aiohttp import web

from music_assistant.helpers.webserver import Webserver


@pytest.fixture
async def server() -> AsyncGenerator[Webserver]:
    """Yield a webserver on a free port that answers a POST with the body it read."""

    async def echo(request: web.Request) -> web.Response:
        return web.Response(body=await request.read())

    webserver = Webserver(logging.getLogger(__name__))
    await webserver.setup("127.0.0.1", 0, static_routes=[("POST", "/echo", echo)])
    try:
        yield webserver
    finally:
        await webserver.close()


async def test_a_compressed_request_body_is_read_as_sent(server: Webserver) -> None:
    """A handler gets the bytes of the request, whatever encoding the request names."""
    body = gzip.compress(b'{"key": "value"}')

    async with (
        aiohttp.ClientSession() as session,
        session.post(
            f"http://127.0.0.1:{server.port}/echo",
            data=body,
            headers={"Content-Encoding": "gzip"},
        ) as response,
    ):
        assert await response.read() == body
