"""WiiM proprietary PlayQueue SOAP transport (experimental)."""

from __future__ import annotations

from logging import Logger
from typing import Any
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from aiohttp import ClientError, ClientSession, ClientTimeout, TCPConnector
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from music_assistant_models.errors import PlayerCommandFailed


class PlayQueueClient:
    """Serialize playlist XML and send fresh, proxy-free HTTP SOAP requests."""

    def __init__(self, endpoint: str, logger: Logger) -> None:
        """Initialize a client for the device HTTP control endpoint."""
        self.endpoint = endpoint
        self.logger = logger

    async def request(self, action: str, *, description_url: str, **args: Any) -> dict[str, str]:
        """Send a SOAP request to the WiiM PlayQueue control endpoint."""
        service = "urn:schemas-wiimu-com:service:PlayQueue:1"
        params = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in args.items())
        body = (
            '<?xml version="1.0"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
            f'<s:Body><u:{action} xmlns:u="{service}">{params}</u:{action}>'
            "</s:Body></s:Envelope>"
        )

        # The discovery URL may differ from the PlayQueue control endpoint.
        url = self.endpoint
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise PlayerCommandFailed("Invalid WiiM PlayQueue HTTP endpoint")

        self.logger.debug(
            "Native queue: sending %s to %s (discovery=%s, bytes=%s)",
            action,
            url,
            description_url,
            len(body.encode()),
        )

        # Use a fresh connection to avoid device-side connection reuse issues.
        try:
            async with (
                ClientSession(
                    connector=TCPConnector(force_close=True),
                    timeout=ClientTimeout(total=8),
                    trust_env=False,
                ) as session,
                session.post(
                    url,
                    data=body.encode(),
                    headers={
                        "Content-Type": 'text/xml; charset="utf-8"',
                        "SOAPAction": f'"{service}#{action}"',
                        "Connection": "close",
                    },
                    allow_redirects=False,
                ) as response,
            ):
                status = response.status
                payload = await response.text(
                    encoding="utf-8",
                    errors="replace",
                )
        except (ClientError, TimeoutError) as err:
            raise PlayerCommandFailed(
                f"WiiM PlayQueue {action} at {url}: {type(err).__name__}: {err}"
            ) from err

        try:
            root = ElementTree.fromstring(payload, forbid_dtd=True)
        except (ElementTree.ParseError, DefusedXmlException) as err:
            raise PlayerCommandFailed(
                f"WiiM PlayQueue {action} at {url}: HTTP {status}, invalid XML: {payload[:300]!r}"
            ) from err

        if root.find(".//{*}Fault") is not None:
            code = root.findtext(".//{*}errorCode", default="unknown")
            description = root.findtext(".//{*}errorDescription", default="unknown")
            raise PlayerCommandFailed(
                f"WiiM PlayQueue {action} at {url}: HTTP {status}, SOAP {code}: {description}"
            )

        if not 200 <= status < 300:
            raise PlayerCommandFailed(f"WiiM PlayQueue {action} at {url}: HTTP {status}")

        if root.find(f".//{{{service}}}{action}Response") is None:
            raise PlayerCommandFailed(f"WiiM PlayQueue {action} at {url}: missing SOAP response")

        self.logger.debug("Native queue: %s succeeded (HTTP %s)", action, status)

        return {element.tag.split("}")[-1]: element.text or "" for element in root.iter()}

    @staticmethod
    def playlist_context(entries: list[tuple[str, str]]) -> str:
        """Build the WiiM playlist XML with escaped DIDL metadata."""
        tracks = "".join(
            f"<Track{i}><URL>{escape(url)}</URL>"
            f"<Metadata>{escape(metadata)}</Metadata><Id>{i}</Id></Track{i}>"
            for i, (url, metadata) in enumerate(entries, 1)
        )
        return (
            '<?xml version="1.0"?><PlayList><ListName>MA-Native</ListName>'
            f"<ListInfo><SourceName>UPnPServer</SourceName>"
            f"<TrackNumber>{len(entries)}</TrackNumber>"
            "<SearchUrl/><Quality>0</Quality><UpdateTime>0</UpdateTime>"
            "<LastPlayIndex>1</LastPlayIndex><SwitchPageMode>0</SwitchPageMode>"
            "<CurrentPage>0</CurrentPage><TotalPages>0</TotalPages></ListInfo>"
            f"<Tracks>{tracks}</Tracks></PlayList>"
        )

    @staticmethod
    def queue_urls(context: str) -> list[str]:
        """Read the ordered nonempty track URLs from a queue response."""
        try:
            root = ElementTree.fromstring(context, forbid_dtd=True)
        except (ElementTree.ParseError, DefusedXmlException) as err:
            raise PlayerCommandFailed("Invalid native queue XML") from err

        tracks = root.find("Tracks")
        if tracks is None:
            raise PlayerCommandFailed("Missing native queue tracks")

        urls: list[str] = []
        for track in tracks:
            url = track.findtext("URL")
            if not url:
                raise PlayerCommandFailed("Missing native queue track URI")
            urls.append(url)

        return urls
