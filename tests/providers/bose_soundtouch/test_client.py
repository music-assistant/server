"""Tests for the Bose SoundTouch API client parsing helpers."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from aiohttp import ClientError, WSMsgType
from defusedxml import ElementTree as DefusedET

from music_assistant.providers.bose_soundtouch.client import SessionConfiguration, SoundtouchDevice
from music_assistant.providers.bose_soundtouch.client import client as client_module
from music_assistant.providers.bose_soundtouch.client.client import (
    create_notification_xml,
    create_zone_xml,
)
from music_assistant.providers.bose_soundtouch.client.exceptions import ApiError, NotFoundError
from music_assistant.providers.bose_soundtouch.client.schema.enums import PlayStatus, SourceStatus
from music_assistant.providers.bose_soundtouch.client.schema.models import Zone, ZoneMember
from music_assistant.providers.bose_soundtouch.helpers import extract_preset_id

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

INFO_XML = """
<info deviceID="ABC123">
  <name>Living Room</name>
  <type>SoundTouch 20</type>
  <networkInfo type="SCM">
    <macAddress>001122334455</macAddress>
    <ipAddress>192.168.1.50</ipAddress>
  </networkInfo>
  <networkInfo type="SMSC">
    <macAddress>66778899AABB</macAddress>
    <ipAddress>10.0.0.9</ipAddress>
  </networkInfo>
  <components>
    <component>
      <componentCategory>SCM</componentCategory>
      <softwareVersion>27.0.6.46330 epdbuild</softwareVersion>
    </component>
  </components>
</info>
"""

NOW_PLAYING_XML = """
<nowPlaying deviceID="ABC123" source="SPOTIFY" sourceAccount="user1">
  <ContentItem source="SPOTIFY"><itemName>My Playlist</itemName></ContentItem>
  <track>Song Title</track>
  <artist>The Artist</artist>
  <album>The Album</album>
  <art artImageStatus="IMAGE_PRESENT">http://192.168.1.50/art.jpg</art>
  <time total="240">42</time>
  <playStatus>PLAY_STATE</playStatus>
</nowPlaying>
"""


def _get_client() -> SoundtouchDevice:
    session_config = Mock()
    session_config.logger = None
    session_config.ip = "10.0.0.9"
    return SoundtouchDevice(session_configuration=session_config)


async def test_parse_info() -> None:
    """Device info is parsed including identifiers and firmware version."""
    client = _get_client()
    with patch.object(client, "_get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = DefusedET.fromstring(INFO_XML)

        info = await client.get_info()

    assert info.device_id == "ABC123"
    assert info.name == "Living Room"
    assert info.model == "SoundTouch 20"
    # the interface we are connected on (10.0.0.9) comes first, even though listed last
    assert info.mac_addresses == ["66778899AABB", "001122334455"]
    assert info.ip_addresses == ["10.0.0.9", "192.168.1.50"]
    assert info.software_version == "27.0.6.46330"


async def test_parse_info_falls_back_to_connection_ip() -> None:
    """When the device reports no network IP, we still have the ip in our session config."""
    client = _get_client()
    with patch.object(client, "_get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = DefusedET.fromstring('<info deviceID="X"><name>N</name></info>')
        info = await client.get_info()

    assert info.ip_addresses == ["10.0.0.9"]


async def test_parse_now_playing() -> None:
    """A playing now_playing snapshot maps to the expected fields."""
    client = _get_client()
    with patch.object(client, "_get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = DefusedET.fromstring(NOW_PLAYING_XML)
        now_playing = await client.get_now_playing()

    assert now_playing.content_item is not None
    assert now_playing.content_item.source == "SPOTIFY"
    assert now_playing.track == "Song Title"
    assert now_playing.artist == "The Artist"
    assert now_playing.album == "The Album"
    assert now_playing.art is not None
    assert now_playing.art.url == "http://192.168.1.50/art.jpg"
    assert now_playing.time_information is not None
    assert now_playing.time_information.total == 240
    assert now_playing.time_information.position == 42
    assert now_playing.play_status in [PlayStatus.PLAY_STATE, PlayStatus.BUFFERING_STATE]


async def test_parse_now_playing_standby() -> None:
    """A standby snapshot reports the STANDBY source."""
    client = _get_client()
    with patch.object(client, "_get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = DefusedET.fromstring(
            '<nowPlaying deviceID="A" source="STANDBY"></nowPlaying>'
        )
        now_playing = await client.get_now_playing()
    assert now_playing.content_item is None
    assert now_playing.source == "STANDBY"
    assert now_playing.track is None


async def test_now_playing_endpoint_probed_once() -> None:
    """Firmware serving only now_playing is detected once, then queried directly."""
    client = _get_client()
    element: Element[str] = DefusedET.fromstring(NOW_PLAYING_XML)

    async def get(endpoint: str) -> Element[str]:
        if endpoint == "nowPlaying":
            raise NotFoundError
        return element

    with patch.object(client, "_get", side_effect=get) as mock_get:
        await client.get_now_playing()
        await client.get_now_playing()

    assert [c.args[0] for c in mock_get.call_args_list] == [
        "nowPlaying",
        "now_playing",
        "now_playing",
    ]


async def test_parse_volume() -> None:
    """Volume level and mute state are parsed."""
    client = _get_client()
    with patch.object(client, "_get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = DefusedET.fromstring(
            "<volume><targetvolume>30</targetvolume>"
            "<actualvolume>28</actualvolume><muteenabled>true</muteenabled></volume>"
        )
        volume = await client.get_volume()

    assert volume.actual_volume == 28
    assert volume.mute_enabled is True


async def test_parse_sources() -> None:
    """Sources are parsed with their ready state."""
    client = _get_client()
    with patch.object(client, "_get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = DefusedET.fromstring(
            '<sources deviceID="A">'
            '<sourceItem source="AUX" sourceAccount="AUX" status="READY">AUX IN</sourceItem>'
            '<sourceItem source="BLUETOOTH" status="UNAVAILABLE">Bluetooth</sourceItem>'
            "</sources>"
        )
        sources = await client.get_sources()

    assert len(sources.sources) == 2
    assert sources.sources[0].source == "AUX"
    assert sources.sources[0].source_account == "AUX"
    assert sources.sources[0].source_name == "AUX IN"
    assert sources.sources[0].status == SourceStatus.READY
    assert sources.sources[1].status != SourceStatus.READY


async def test_parse_zone_master() -> None:
    """A zone master reports its members."""
    client = _get_client()
    with patch.object(client, "_get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = DefusedET.fromstring(
            '<zone master="ABC"><member ipaddress="192.168.1.51">DEF</member></zone>'
        )
        zone = await client.get_zone()

    assert zone.leader is not None
    assert zone.leader.mac == "ABC"
    assert zone.members
    assert ZoneMember(ip="192.168.1.51", mac="DEF") in zone.members


async def test_parse_zone_empty() -> None:
    """An empty zone response yields no master and no members."""
    client = _get_client()
    with patch.object(client, "_get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = DefusedET.fromstring("<zone />")

        zone = await client.get_zone()

    if zone.leader is not None:
        assert zone.leader.ip is None
        assert zone.leader.mac is None
    assert len(zone.members) == 0


@pytest.mark.parametrize(
    "body",
    [
        b"<nowPlaying><track>Song",
        b'<!DOCTYPE x [<!ENTITY a "b">]><nowPlaying>&a;</nowPlaying>',
    ],
    ids=["truncated", "entity"],
)
async def test_get_malformed_xml_raises_api_error(body: bytes) -> None:
    """Malformed xml from the speaker surfaces as an ApiError, which callers already handle."""
    client = _get_client()
    response = Mock(status=200, content_type="text/xml", read=AsyncMock(return_value=body))
    with patch.object(client.session_config.session, "get") as mock_get:
        mock_get.return_value.__aenter__.return_value = response
        with pytest.raises(ApiError, match="malformed xml"):
            await client.get_now_playing()


def _ws_connection(*messages: tuple[WSMsgType, str | bytes | None]) -> MagicMock:
    connection = MagicMock()
    connection.__aenter__.return_value.__aiter__.return_value = [
        Mock(type=msg_type, data=data) for msg_type, data in messages
    ]
    return connection


async def test_websocket_notification_loop_reconnects() -> None:
    """Notifications keep arriving after the speaker closes the channel or a connect fails."""
    client = _get_client()
    on_connect = Mock()
    connections = [
        _ws_connection(
            (WSMsgType.TEXT, b"a"),
            (WSMsgType.BINARY, "é".encode("latin-1")),
            (WSMsgType.CLOSE, None),
        ),
        ClientError(),
        _ws_connection((WSMsgType.TEXT, "ç".encode("latin-1"))),
    ]
    messages: list[str] = []
    with (
        patch.object(
            client.session_config.session, "ws_connect", side_effect=connections
        ) as ws_connect,
        patch("asyncio.sleep", new_callable=AsyncMock),
    ):
        async with contextlib.aclosing(
            client.websocket_notification_loop(on_connect=on_connect)
        ) as notifications:
            async for message in notifications:
                messages.append(message)
                if len(messages) == 3:
                    break

    assert messages == ["a", "é", "ç"]
    assert ws_connect.call_args.kwargs["decode_text"] is False
    assert on_connect.call_count == 2


async def test_build_zone_xml() -> None:
    """Zone request bodies are built with master and member entries."""
    leader = ZoneMember(ip="1.2.3.4", mac="MASTER")
    member = ZoneMember(ip="1.2.3.5", mac="SLAVE")
    zone = Zone(leader=leader, members=[leader, member])

    assert create_zone_xml(zone) == (
        '<zone master="MASTER">'
        '<member ipaddress="1.2.3.4">MASTER</member>'
        '<member ipaddress="1.2.3.5">SLAVE</member>'
        "</zone>"
    )


async def test_build_notification_xml() -> None:
    """The notification body includes the app key, url and volume, escaping the url."""
    xml = create_notification_xml("KEY", "http://host/stream?a=1&b=2", volume=25)
    assert "<app_key>KEY</app_key>" in xml
    assert "<url>http://host/stream?a=1&amp;b=2</url>" in xml
    assert "<volume>25</volume>" in xml


def test_build_notification_xml_without_volume() -> None:
    """The notification body omits the volume element when no volume is given."""
    xml = create_notification_xml("KEY", "http://host/stream")
    assert "<volume>" not in xml


def test_extract_preset_id() -> None:
    """A preset button press is detected from a websocket message."""
    assert extract_preset_id('<updates deviceID="A"><preset id="3"/></updates>') == 3


def test_extract_preset_id_no_preset() -> None:
    """A message without a preset element returns None."""
    assert extract_preset_id('<updates deviceID="A"><nowPlayingUpdated/></updates>') is None


def test_extract_preset_id_invalid_xml() -> None:
    """A non-XML message returns None instead of raising."""
    assert extract_preset_id("not xml at all") is None


def test_extract_preset_id_non_numeric() -> None:
    """A non-numeric preset id returns None instead of raising."""
    assert extract_preset_id('<preset id="abc"/>') is None


async def test_websocket_reconnect_backs_off_on_repeated_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The notification channel retries quickly, then backs off while the speaker is gone."""
    session = MagicMock()
    session.ws_connect = MagicMock(side_effect=ClientError("speaker gone"))
    device = SoundtouchDevice(
        session_configuration=SessionConfiguration(session=session, ip="192.168.1.2")
    )
    delays: list[float] = []

    async def _sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) == 3:
            raise asyncio.CancelledError

    # the loop sleeps through its module's asyncio between reconnect attempts
    monkeypatch.setattr(f"{client_module.__name__}.asyncio.sleep", _sleep)

    with pytest.raises(asyncio.CancelledError):
        async for _message in device.websocket_notification_loop():
            pass

    assert delays == [1, 2, 4]


def test_decode_notification_accepts_latin1() -> None:
    """Latin-1 bytes in a text frame are decoded instead of dropping the connection."""
    assert client_module.decode_notification("<t>Síndico</t>".encode()) == "<t>Síndico</t>"
    assert client_module.decode_notification("<t>Síndico</t>".encode("latin-1")) == "<t>Síndico</t>"
