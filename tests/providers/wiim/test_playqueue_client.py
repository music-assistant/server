"""Tests for the WiiM PlayQueue SOAP transport."""

from logging import getLogger
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ServerDisconnectedError
from defusedxml import ElementTree
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.providers.wiim.playqueue_client import PlayQueueClient

MODULE = "music_assistant.providers.wiim.playqueue_client"
ENDPOINT = "http://192.0.2.1:59152/upnp/control/PlayQueue1"
DESCRIPTION = "http://192.0.2.1:49152/description.xml"
SERVICE = "urn:schemas-wiimu-com:service:PlayQueue:1"


def _response(action: str, contents: str = "") -> str:
    return (
        f'<Envelope><Body><u:{action}Response xmlns:u="{SERVICE}">'
        f"{contents}</u:{action}Response></Body></Envelope>"
    )


@pytest.fixture
def client() -> PlayQueueClient:
    """Return a client with a documentation-only device address."""
    return PlayQueueClient(ENDPOINT, getLogger(__name__))


@pytest.fixture
def session() -> MagicMock:
    """Mock aiohttp's async session and response context managers."""
    session = MagicMock()
    session.__aenter__.return_value = session
    response = session.post.return_value.__aenter__.return_value
    response.status = 200
    response.text = AsyncMock(return_value=_response("CreateQueue"))
    return session


@pytest.mark.asyncio
async def test_request_serializes_playlist(client: PlayQueueClient, session: MagicMock) -> None:
    """Send escaped nested XML to the control URL without redirects or proxies."""
    url = "http://192.0.2.2/single/track.wav?a=1&b=2"
    metadata = "<DIDL-Lite><title>A &amp; B</title></DIDL-Lite>"
    context = client.playlist_context([(url, metadata)])
    with (
        patch(f"{MODULE}.ClientSession", return_value=session) as factory,
        patch(f"{MODULE}.TCPConnector") as connector,
    ):
        await client.request("CreateQueue", description_url=DESCRIPTION, QueueContext=context)
    connector.assert_called_once_with(force_close=True)
    assert factory.call_args.kwargs["trust_env"] is False
    assert factory.call_args.kwargs["timeout"].total == 8
    session.post.assert_called_once()
    assert session.post.call_args.args == (ENDPOINT,)
    kwargs = session.post.call_args.kwargs
    assert kwargs["allow_redirects"] is False
    assert kwargs["headers"]["SOAPAction"] == f'"{SERVICE}#CreateQueue"'
    assert kwargs["headers"]["Connection"] == "close"
    envelope = ElementTree.fromstring(kwargs["data"], forbid_dtd=True)
    queue_context = envelope.findtext(".//QueueContext")
    assert queue_context is not None
    playlist = ElementTree.fromstring(queue_context, forbid_dtd=True)
    assert playlist.findtext("ListInfo/TrackNumber") == "1"
    assert playlist.findtext("Tracks/Track1/URL") == url
    assert playlist.findtext("Tracks/Track1/Metadata") == metadata
    session.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_queue_index(client: PlayQueueClient, session: MagicMock) -> None:
    """Read the device's native one-based index and queue size."""
    response = session.post.return_value.__aenter__.return_value
    response.text.return_value = _response(
        "GetQueueIndex", "<CurrentIndex>2</CurrentIndex><TrackNums>3</TrackNums>"
    )
    with patch(f"{MODULE}.ClientSession", return_value=session):
        result = await client.request(
            "GetQueueIndex", description_url=DESCRIPTION, QueueName="CurrentQueue"
        )
    assert result["CurrentIndex"] == "2"
    assert result["TrackNums"] == "3"


@pytest.mark.parametrize(
    ("status", "payload", "message"),
    [
        (
            500,
            "<Envelope><Fault><errorCode>501</errorCode>"
            "<errorDescription>queue missing</errorDescription></Fault></Envelope>",
            "SOAP 501: queue missing",
        ),
        (503, "<Envelope/>", "HTTP 503"),
        (302, "<Envelope/>", "HTTP 302"),
        (200, "<broken", "invalid XML"),
        (200, "<!DOCTYPE Envelope><Envelope/>", "invalid XML"),
        (200, _response("OtherAction"), "missing SOAP response"),
    ],
)
@pytest.mark.asyncio
async def test_invalid_soap_response(
    client: PlayQueueClient, session: MagicMock, status: int, payload: str, message: str
) -> None:
    """Reject SOAP faults, HTTP failures, malformed XML, DTDs and wrong actions."""
    response = session.post.return_value.__aenter__.return_value
    response.status = status
    response.text.return_value = payload
    with (
        patch(f"{MODULE}.ClientSession", return_value=session),
        pytest.raises(PlayerCommandFailed, match=message),
    ):
        await client.request("CreateQueue", description_url=DESCRIPTION)


@pytest.mark.parametrize("error", [ServerDisconnectedError("disconnected"), TimeoutError()])
@pytest.mark.asyncio
async def test_network_failure(
    client: PlayQueueClient, session: MagicMock, error: Exception
) -> None:
    """Translate transport failures into a player command failure and close the session."""
    session.post.return_value.__aenter__.side_effect = error
    with (
        patch(f"{MODULE}.ClientSession", return_value=session),
        pytest.raises(PlayerCommandFailed, match="WiiM PlayQueue CreateQueue"),
    ):
        await client.request("CreateQueue", description_url=DESCRIPTION)
    session.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("endpoint", ["file:///tmp/test", "ftp://example.test/a", "http:///a"])
@pytest.mark.asyncio
async def test_invalid_endpoint(endpoint: str) -> None:
    """Reject non-HTTP or hostless URLs before creating a session."""
    client = PlayQueueClient(endpoint, getLogger(__name__))
    with (
        patch(f"{MODULE}.ClientSession") as factory,
        pytest.raises(PlayerCommandFailed, match="Invalid WiiM PlayQueue HTTP endpoint"),
    ):
        await client.request("CreateQueue", description_url=DESCRIPTION)
    factory.assert_not_called()


def test_queue_urls_round_trip() -> None:
    """Preserve ordering and URL escaping across playlist serialization."""
    urls = ["http://example.test/a?x=1&y=2", "http://example.test/b"]
    context = PlayQueueClient.playlist_context([(url, "<meta/>") for url in urls])
    assert PlayQueueClient.queue_urls(context) == urls


@pytest.mark.parametrize(
    "context",
    [
        "<broken",
        "<!DOCTYPE PlayList><PlayList/>",
        "<PlayList/>",
        "<PlayList><Tracks><Track1><URL/></Track1></Tracks></PlayList>",
    ],
)
def test_invalid_queue_context(context: str) -> None:
    """Reject malformed or incomplete playlist responses."""
    with pytest.raises(
        PlayerCommandFailed,
        match=r"Invalid native queue XML|Missing native queue",
    ):
        PlayQueueClient.queue_urls(context)
