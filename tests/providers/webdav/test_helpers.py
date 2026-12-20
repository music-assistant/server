"""Tests for the WebDAV helper functions."""

from __future__ import annotations

from typing import Any, Self, cast

import aiohttp
import pytest

from music_assistant.providers.webdav.helpers import build_webdav_url, webdav_propfind

BASE_URL = "https://host.example/remote.php/dav/files/user/Music"

EMPTY_MULTISTATUS = (
    '<?xml version="1.0" encoding="utf-8"?>\n<d:multistatus xmlns:d="DAV:"></d:multistatus>'
)


class _FakeResponse:
    """Minimal async-context-manager stand-in for an aiohttp response."""

    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def text(self) -> str:
        return self._body


class _FakeSession:
    """Capture the headers passed to session.request for assertion."""

    def __init__(self, response: _FakeResponse) -> None:
        self._response = response
        self.last_headers: dict[str, str] | None = None

    def request(self, _method: str, _url: str, *, headers: dict[str, str], **_kwargs: Any) -> Any:
        self.last_headers = headers
        return self._response


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("Artist/Album", f"{BASE_URL}/Artist/Album"),
        ("/Artist/Album", f"{BASE_URL}/Artist/Album"),
        # reserved characters must be percent-encoded, not interpreted as
        # params/query/fragment/scheme by the URL machinery
        ("Live; Unplugged", f"{BASE_URL}/Live%3B%20Unplugged"),
        ("Die drei ???", f"{BASE_URL}/Die%20drei%20%3F%3F%3F"),
        ("Rock #1", f"{BASE_URL}/Rock%20%231"),
        ("Live: In Concert", f"{BASE_URL}/Live%3A%20In%20Concert"),
        # the path separator and umlauts are handled as expected
        ("Sigur Rós/Ágætis", f"{BASE_URL}/Sigur%20R%C3%B3s/%C3%81g%C3%A6tis"),
    ],
)
def test_build_webdav_url_encodes_reserved_characters(path: str, expected: str) -> None:
    """Reserved characters in resource paths must be percent-encoded."""
    assert build_webdav_url(BASE_URL, path) == expected


def test_build_webdav_url_passes_through_absolute_urls() -> None:
    """An absolute URL (e.g. from a playlist line) must be returned unchanged."""
    absolute = "http://other.example/song.mp3"
    assert build_webdav_url(BASE_URL, absolute) == absolute


async def test_webdav_propfind_sends_authorization_header() -> None:
    """A provided auth_header must be sent as the Authorization request header."""
    session = _FakeSession(_FakeResponse(207, EMPTY_MULTISTATUS))
    auth_header = aiohttp.encode_basic_auth("user", "pass")

    await webdav_propfind(
        cast("aiohttp.ClientSession", session),
        BASE_URL,
        depth=0,
        auth_header=auth_header,
    )

    assert session.last_headers is not None
    assert session.last_headers["Authorization"] == auth_header


async def test_webdav_propfind_omits_authorization_header_when_unset() -> None:
    """Without credentials no Authorization header must be sent."""
    session = _FakeSession(_FakeResponse(207, EMPTY_MULTISTATUS))

    await webdav_propfind(
        cast("aiohttp.ClientSession", session),
        BASE_URL,
        depth=0,
        auth_header=None,
    )

    assert session.last_headers is not None
    assert "Authorization" not in session.last_headers


async def test_webdav_propfind_parses_etag_from_single_propstat() -> None:
    """A normal single-propstat response yields a normalized (unquoted, non-weak) ETag."""
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:">
    <d:response>
        <d:href>{BASE_URL}/track.mp3</d:href>
        <d:propstat>
            <d:prop>
                <d:resourcetype/>
                <d:getcontentlength>1234</d:getcontentlength>
                <d:getlastmodified>Mon, 01 Jan 2024 00:00:00 GMT</d:getlastmodified>
                <d:getetag>W/"abc123"</d:getetag>
            </d:prop>
            <d:status>HTTP/1.1 200 OK</d:status>
        </d:propstat>
    </d:response>
</d:multistatus>"""
    session = _FakeSession(_FakeResponse(207, body))

    items = await webdav_propfind(cast("aiohttp.ClientSession", session), BASE_URL, depth=1)

    assert len(items) == 1
    assert items[0].name == "track.mp3"
    assert items[0].is_dir is False
    assert items[0].size == 1234
    assert items[0].etag == "abc123"  # weak-tag prefix and quotes stripped


async def test_webdav_propfind_merges_split_propstat_blocks() -> None:
    """
    A server splitting an unsupported getetag into its own failed propstat is tolerated.

    A response with an earlier 404 propstat (only offering getetag) must not shadow the
    resourcetype/getlastmodified/getcontentlength carried by a later, successful propstat.
    """
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:">
    <d:response>
        <d:href>{BASE_URL}/Album</d:href>
        <d:propstat>
            <d:prop>
                <d:getetag/>
            </d:prop>
            <d:status>HTTP/1.1 404 Not Found</d:status>
        </d:propstat>
        <d:propstat>
            <d:prop>
                <d:resourcetype><d:collection/></d:resourcetype>
                <d:getlastmodified>Mon, 01 Jan 2024 00:00:00 GMT</d:getlastmodified>
                <d:displayname>Album</d:displayname>
            </d:prop>
            <d:status>HTTP/1.1 200 OK</d:status>
        </d:propstat>
    </d:response>
</d:multistatus>"""
    session = _FakeSession(_FakeResponse(207, body))

    items = await webdav_propfind(cast("aiohttp.ClientSession", session), BASE_URL, depth=1)

    assert len(items) == 1
    assert items[0].name == "Album"
    assert items[0].is_dir is True  # resourcetype must not be lost to the failed propstat
    assert items[0].last_modified == "Mon, 01 Jan 2024 00:00:00 GMT"
    assert items[0].etag is None  # genuinely unsupported by this server


async def test_webdav_propfind_parses_server_root_without_displayname() -> None:
    """A share served at the server root, with an empty displayname, parses without error."""
    body = """<?xml version="1.0" encoding="UTF-8"?>
<D:multistatus xmlns:D="DAV:">
    <D:response>
        <D:href>/</D:href>
        <D:propstat>
            <D:prop>
                <D:getlastmodified>Mon, 01 Jan 0001 00:00:00 GMT</D:getlastmodified>
                <D:resourcetype><D:collection/></D:resourcetype>
                <D:displayname></D:displayname>
            </D:prop>
            <D:status>HTTP/1.1 200 OK</D:status>
        </D:propstat>
    </D:response>
</D:multistatus>"""
    session = _FakeSession(_FakeResponse(207, body))

    items = await webdav_propfind(
        cast("aiohttp.ClientSession", session), "https://host.example:8080/", depth=0
    )

    assert len(items) == 1
    assert items[0].name == ""
    assert items[0].is_dir is True
