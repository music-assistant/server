"""Tests for the Tonie Cloud client, against a stand-in of the cloud served by aiohttp."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from aiohttp import BodyPartReader, ClientSession, web
from aiohttp.test_utils import TestServer

from music_assistant.providers.creative_tonie import tonie_cloud
from music_assistant.providers.creative_tonie.tonie_cloud import (
    TonieAuthError,
    TonieCloud,
    TonieCloudError,
)

USERNAME = "parent@example.com"
PASSWORD = "secret"

TONIE: dict[str, Any] = {
    "id": "t1",
    "householdId": "h1",
    "name": "Lion",
    "imageUrl": "https://example.com/lion.png",
    "secondsPresent": 300.0,
    "secondsRemaining": 5100.0,
    "chaptersPresent": 2,
    "chaptersRemaining": 97,
    "transcoding": False,
    "chapters": [
        {"id": "c1", "title": "Lullaby", "file": "f1", "seconds": 100.0, "transcoding": False},
        {"id": "c2", "title": "Story", "file": "f2", "seconds": 200.0, "transcoding": False},
    ],
}


@dataclass
class FakeCloud:
    """What the stand-in received, and how it answers."""

    tokens_issued: int = 0
    # a request with this token is answered with 401, as for an expired token
    revoked: set[str] = field(default_factory=set)
    requests: list[tuple[str, str, Any]] = field(default_factory=list)
    upload_fields: list[str] = field(default_factory=list)
    uploaded: bytes = b""
    # every token is refused, as for a locked account
    refuse_all: bool = False
    # a page instead of the API, as during maintenance
    maintenance: bool = False


def _app(cloud: FakeCloud) -> web.Application:
    async def token(request: web.Request) -> web.Response:
        data = await request.post()
        if (data.get("username"), data.get("password")) != (USERNAME, PASSWORD):
            return web.json_response({"error": "invalid_grant"}, status=401)
        assert data.get("client_id") == tonie_cloud.CLIENT_ID
        cloud.tokens_issued += 1
        return web.json_response({"access_token": f"token{cloud.tokens_issued}", "expires_in": 300})

    async def api(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ")
        if not auth.startswith("Bearer ") or token in cloud.revoked or cloud.refuse_all:
            return web.json_response({"error": "unauthorized"}, status=401)
        if cloud.maintenance:
            return web.Response(text="<html>Maintenance</html>", content_type="text/html")
        body = await request.json() if request.can_read_body else None
        path = request.match_info["path"]
        cloud.requests.append((request.method, path, body))
        base = f"{request.scheme}://{request.host}"
        answers: dict[tuple[str, str], Any] = {
            ("GET", "households"): [{"id": "h1"}],
            ("GET", "households/h1/creativetonies"): [TONIE],
            ("GET", "households/h1/creativetonies/t1"): TONIE,
            ("PATCH", "households/h1/creativetonies/t1"): TONIE,
            ("POST", "households/h1/creativetonies/t1/chapters"): TONIE,
            ("POST", "file"): {
                "fileId": "file42",
                "request": {"url": f"{base}/s3", "fields": {"key": "k42", "policy": "p"}},
            },
            ("GET", "config"): {"maxChapters": 99},
        }
        if (request.method, path) not in answers:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(answers[(request.method, path)])

    async def s3(request: web.Request) -> web.Response:
        reader = await request.multipart()
        async for part in reader:
            assert isinstance(part, BodyPartReader)
            assert part.name is not None
            cloud.upload_fields.append(part.name)
            if part.name == "file":
                cloud.uploaded = await part.read()
        return web.Response(status=204)

    app = web.Application()
    app.router.add_post("/token", token)
    app.router.add_route("*", "/v2/{path:.*}", api)
    app.router.add_post("/s3", s3)
    return app


@pytest.fixture
def fake_cloud() -> FakeCloud:
    """Return the state of the stand-in."""
    return FakeCloud()


@pytest.fixture
async def http(
    fake_cloud: FakeCloud, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ClientSession]:
    """Serve the stand-in and point the client to it."""
    server = TestServer(_app(fake_cloud))
    await server.start_server()
    monkeypatch.setattr(tonie_cloud, "API_URL", str(server.make_url("/v2")))
    monkeypatch.setattr(tonie_cloud, "TOKEN_URL", str(server.make_url("/token")))
    async with ClientSession() as session:
        yield session
    await server.close()


async def test_lists_creative_tonies_of_all_households(http: ClientSession) -> None:
    """The tonies come with their chapters, and the key joins household and tonie id."""
    tonies = await TonieCloud(http, USERNAME, PASSWORD).get_creative_tonies()

    assert len(tonies) == 1
    tonie = tonies[0]
    assert tonie.key == "h1/t1"
    assert tonie.name == "Lion"
    assert tonie.seconds_present + tonie.seconds_remaining == 5400
    assert tonie.chapters_present + tonie.chapters_remaining == 99
    assert [(c.id, c.title, c.seconds) for c in tonie.chapters] == [
        ("c1", "Lullaby", 100.0),
        ("c2", "Story", 200.0),
    ]
    assert tonie.chapters[0].raw == TONIE["chapters"][0]


async def test_logs_in_once_and_reuses_the_token(
    http: ClientSession, fake_cloud: FakeCloud
) -> None:
    """Several requests share one token."""
    cloud = TonieCloud(http, USERNAME, PASSWORD)
    await cloud.get_creative_tonies()
    await cloud.get_config()

    assert fake_cloud.tokens_issued == 1


async def test_logs_in_again_when_the_token_is_refused(
    http: ClientSession, fake_cloud: FakeCloud
) -> None:
    """A 401 of the API leads to a new login and one retry."""
    cloud = TonieCloud(http, USERNAME, PASSWORD)
    await cloud.get_config()
    fake_cloud.revoked.add("token1")

    assert await cloud.get_config() == {"maxChapters": 99}
    assert fake_cloud.tokens_issued == 2


async def test_wrong_password_raises_auth_error(http: ClientSession) -> None:
    """Wrong credentials are told apart from other errors."""
    with pytest.raises(TonieAuthError):
        await TonieCloud(http, USERNAME, "wrong").get_creative_tonies()


async def test_error_of_the_api_raises_cloud_error(http: ClientSession) -> None:
    """An error status of the API becomes a TonieCloudError with the status."""
    cloud = TonieCloud(http, USERNAME, PASSWORD)
    with pytest.raises(TonieCloudError, match="404"):
        await cloud.get_creative_tonie("h1/unknown")


async def test_a_token_refused_again_raises_auth_error(
    http: ClientSession, fake_cloud: FakeCloud
) -> None:
    """When the new token is refused as well, the login is the problem, not the cloud."""
    fake_cloud.refuse_all = True
    with pytest.raises(TonieAuthError):
        await TonieCloud(http, USERNAME, PASSWORD).get_creative_tonies()
    assert fake_cloud.tokens_issued == 2


async def test_a_page_instead_of_the_api_raises_cloud_error(
    http: ClientSession, fake_cloud: FakeCloud
) -> None:
    """An answer that is no JSON is an error of the cloud, which the plugin handles."""
    fake_cloud.maintenance = True
    with pytest.raises(TonieCloudError, match="no JSON"):
        await TonieCloud(http, USERNAME, PASSWORD).get_creative_tonies()


async def test_an_unexpected_answer_raises_cloud_error(http: ClientSession) -> None:
    """A tonie without the fields the plugin needs is an error of the cloud."""
    cloud = TonieCloud(http, USERNAME, PASSWORD)
    with (
        patch.object(cloud, "_request", return_value={"name": "no id"}),
        pytest.raises(TonieCloudError, match="Unexpected answer"),
    ):
        await cloud.get_creative_tonie("h1/t1")


async def test_upload_sends_the_form_fields_and_the_file_last(
    http: ClientSession, fake_cloud: FakeCloud, tmp_path: Path
) -> None:
    """The file goes to the storage with the fields the cloud asked for, file field last."""
    audio = tmp_path / "track.mp3"
    audio.write_bytes(b"ID3 fake mp3")

    file_id = await TonieCloud(http, USERNAME, PASSWORD).upload_file(audio, "audio/mpeg")

    assert file_id == "file42"
    assert fake_cloud.upload_fields == ["key", "policy", "file"]
    assert fake_cloud.uploaded == b"ID3 fake mp3"


async def test_chapters_are_added_and_set(http: ClientSession, fake_cloud: FakeCloud) -> None:
    """A new chapter is posted with its file; setting the chapters patches the tonie."""
    cloud = TonieCloud(http, USERNAME, PASSWORD)
    tonie = await cloud.get_creative_tonie("h1/t1")

    await cloud.add_chapter(tonie, "file42", "New song")
    await cloud.set_chapters(tonie, [tonie.chapters[1].raw])

    assert fake_cloud.requests[-2:] == [
        (
            "POST",
            "households/h1/creativetonies/t1/chapters",
            {"title": "New song", "file": "file42"},
        ),
        ("PATCH", "households/h1/creativetonies/t1", {"chapters": [TONIE["chapters"][1]]}),
    ]
