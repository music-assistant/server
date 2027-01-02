"""Tests for DLNA renderers on ohNet (Linn), which has its own names for the state variables."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from xml.sax.saxutils import escape

import pytest
from async_upnp_client.client import UpnpRequester
from async_upnp_client.const import HttpRequest, HttpResponse
from music_assistant_models.enums import PlaybackState

from music_assistant.providers.dlna import provider as provider_module
from music_assistant.providers.dlna.helpers import standardize_state_variables
from music_assistant.providers.dlna.player import DLNAPlayer
from music_assistant.providers.dlna.provider import DLNAPlayerProvider
from tests.common import MockProvider

BASE_URL = "http://192.168.1.60:55178"
TRACK_URI = "http://192.168.1.2:8097/single/track.flac"
TRACK_METADATA = (
    '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"'
    ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
    ' xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
    '<item id="1" parentID="0" restricted="1"><dc:title>Track One</dc:title>'
    "<upnp:class>object.item.audioItem.musicTrack</upnp:class></item></DIDL-Lite>"
)
# per service, the output arguments of each action with the value the renderer answers
SERVICES = {
    "AVTransport": {
        "SetAVTransportURI": {},
        "GetTransportInfo": {"CurrentTransportState": "PLAYING"},
        "GetPositionInfo": {
            "TrackDuration": "0:03:20",
            "TrackMetaData": TRACK_METADATA,
            "TrackURI": TRACK_URI,
            "RelTime": "0:00:42",
        },
    },
    "RenderingControl": {"SetVolume": {}, "GetVolume": {"CurrentVolume": "40"}},
}


class _LinnRequester(UpnpRequester):
    """Requester that answers as a Linn that takes no event subscriptions."""

    async def async_http_request(self, http_request: HttpRequest) -> HttpResponse:
        """Answer a request for a description or an action."""
        path = http_request.url.removeprefix(BASE_URL).strip("/")
        if http_request.method == "GET":
            body = _service_description(path) if path in SERVICES else _device_description()
            return HttpResponse(200, {}, body)
        if http_request.method != "POST":
            return HttpResponse(501, {}, None)
        action = http_request.headers["SOAPAction"].strip('"').split("#")[1]
        values = "".join(f"<{k}>{escape(v)}</{k}>" for k, v in SERVICES[path][action].items())
        return HttpResponse(
            200,
            {},
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
            f'<u:{action}Response xmlns:u="urn:schemas-upnp-org:service:{path}:1">{values}'
            f"</u:{action}Response></s:Body></s:Envelope>",
        )


def _device_description() -> str:
    """Return the device description of the renderer."""
    services = "".join(
        f"<service><serviceType>urn:schemas-upnp-org:service:{name}:1</serviceType>"
        f"<serviceId>urn:upnp-org:serviceId:{name}</serviceId><SCPDURL>/{name}</SCPDURL>"
        f"<controlURL>/{name}</controlURL><eventSubURL>/{name}</eventSubURL></service>"
        for name in SERVICES
    )
    return (
        '<root xmlns="urn:schemas-upnp-org:device-1-0"><device>'
        "<deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>"
        "<friendlyName>Linn</friendlyName><manufacturer>Linn Products Ltd</manufacturer>"
        f"<modelName>Klimax DSM</modelName><UDN>uuid:linn</UDN><serviceList>{services}"
        "</serviceList></device></root>"
    )


def _service_description(service: str) -> str:
    """Return a service description as ohNet writes it."""
    actions = variables = ""
    for action, outputs in SERVICES[service].items():
        arguments = ""
        for name in outputs:
            variable = f"A_ARG_TYPE_{action}_{name}"
            arguments += (
                f"<argument><name>{name}</name><direction>out</direction>"
                f"<relatedStateVariable>{variable}</relatedStateVariable></argument>"
            )
            variables += (
                f'<stateVariable sendEvents="no"><name>{variable}</name>'
                "<dataType>string</dataType></stateVariable>"
            )
        actions += f"<action><name>{action}</name><argumentList>{arguments}</argumentList></action>"
    return (
        f'<scpd xmlns="urn:schemas-upnp-org:service-1-0"><actionList>{actions}</actionList>'
        '<serviceStateTable><stateVariable sendEvents="yes"><name>LastChange</name>'
        f"<dataType>string</dataType></stateVariable>{variables}</serviceStateTable></scpd>"
    )


@pytest.fixture
async def linn() -> DLNAPlayer:
    """Return a player connected to a Linn through the UPnP factory of the provider."""
    dlna = cast("Any", DLNAPlayerProvider.__new__(DLNAPlayerProvider))
    dlna.mass = MagicMock()
    dlna.config = MagicMock(instance_id="dlna")
    with patch.object(provider_module, "AiohttpSessionRequester", return_value=_LinnRequester()):
        await dlna.handle_async_init()
    provider: Any = MockProvider("dlna", instance_id="dlna_test")
    provider.mass.streams.base_url = "http://192.168.1.2:8097"
    provider.upnp_factory = dlna.upnp_factory
    provider.notify_server = dlna.notify_server
    player = DLNAPlayer(provider, "uuid:linn", f"{BASE_URL}/device.xml")
    await player._device_connect()
    return player


async def test_polled_state(linn: DLNAPlayer) -> None:
    """A poll picks up the state, track and position, and leaves the volume unknown."""
    await linn.poll()
    await linn.set_dynamic_attributes()

    assert linn.playback_state == PlaybackState.PLAYING
    assert linn.current_media is not None
    assert linn.current_media.uri == TRACK_URI
    assert linn.current_media.title == "Track One"
    assert linn.current_media.duration == 200
    assert linn.elapsed_time == 42
    assert linn.volume_level is None


async def test_evented_state(linn: DLNAPlayer) -> None:
    """A pause, which the renderer sends as an event, is picked up without a poll."""
    assert linn.device is not None
    linn._update_player = AsyncMock()  # type: ignore[method-assign]
    transport = linn.device.profile_device.service("urn:schemas-upnp-org:service:AVTransport:1")
    last_change = transport.state_variable("LastChange")
    last_change.upnp_value = (
        '<Event><InstanceID val="0"><TransportState val="PAUSED_PLAYBACK"/></InstanceID></Event>'
    )

    linn.device._on_event(transport, [last_change])
    await linn.set_dynamic_attributes()

    assert linn.playback_state == PlaybackState.PAUSED


def test_trailing_nul_is_stripped() -> None:
    """A service description that ends in a NUL, as some renderers send it, stays parsable."""
    description = _service_description("RenderingControl")

    response = standardize_state_variables(HttpResponse(200, {}, description + "\0"))

    assert response.body == description
