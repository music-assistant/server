"""
UPnP of the Sonos speakers: the settings the websocket api cannot change, and their events.

The websocket api reads most settings but sets only the home theater options, and sends no
event when a setting changes. The UPnP services of a speaker (port 1400, a port per zone on an
Amp Multi) do both, and also report whether something is connected to its line-in. Events are
received on Music Assistant's stream server, which the speakers reach anyway to fetch the audio.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

import aiohttp
import defusedxml.ElementTree as DefusedET
from aiohttp.web import Request, Response
from async_upnp_client.aiohttp import AiohttpSessionRequester
from async_upnp_client.client_factory import UpnpFactory
from async_upnp_client.const import HttpRequest
from async_upnp_client.event_handler import UpnpEventHandler, UpnpNotifyServer
from async_upnp_client.exceptions import UpnpError

from .const import (
    AV_TRANSPORT_SERVICE,
    EVENT_SUBSCRIPTION_TIMEOUT,
    EVENTS_PATH,
    RENDERING_CONTROL_SERVICE,
    UPNP_TIMEOUT,
    UPNP_TIMEOUT_LIMIT,
)

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Mapping, Sequence

    from async_upnp_client.client import UpnpDevice, UpnpService, UpnpStateVariable

    from music_assistant import MusicAssistant

# a timeout is a TimeoutError (UpnpConnectionTimeoutError included)
UPNP_ERRORS = (UpnpError, aiohttp.ClientError, OSError, TimeoutError)

ChangeCallback = Callable[[dict[str, str]], None]


class SonosUpnp(UpnpNotifyServer):  # type: ignore[misc,unused-ignore]
    """The UPnP of all Sonos speakers, with their events received on the stream server."""

    def __init__(self, mass: MusicAssistant, logger: logging.Logger) -> None:
        """
        Start receiving events; a speaker is reached with ``speaker``.

        :param mass: The Music Assistant instance.
        :param logger: The provider's logger.
        """
        self._mass = mass
        self._logger = logger
        requester = AiohttpSessionRequester(mass.http_session_no_ssl, timeout=UPNP_TIMEOUT)
        # a speaker's service descriptions are not always strict UPnP
        self.factory = UpnpFactory(requester, non_strict=True)
        self.event_handler = UpnpEventHandler(self, requester)
        self._unregister = mass.streams.register_dynamic_route(
            EVENTS_PATH, self._handle_request, method="NOTIFY"
        )

    @property
    def callback_url(self) -> str:
        """Return the URL the speakers send their events to."""
        return f"{self._mass.streams.base_url}{EVENTS_PATH}"

    def close(self) -> None:
        """Stop receiving events; the speakers end their own subscriptions on unload."""
        self._unregister()

    async def _handle_request(self, request: Request) -> Response:
        # a speaker can send a name in another encoding than it says; decode leniently
        body = (await request.read()).decode("utf-8", errors="replace")
        http_request = HttpRequest(
            method=request.method, url=str(request.url), headers=request.headers, body=body
        )
        try:
            status = await self.event_handler.handle_notify(http_request)
        except (DefusedET.ParseError, ValueError) as err:
            self._logger.debug("Ignoring an unreadable event from %s: %r", request.remote, err)
            return Response(status=400)
        return Response(status=status)


class SonosSpeakerUpnp:
    """
    The UPnP services of one speaker: action calls and the events of its services.

    After UPNP_TIMEOUT_LIMIT timeouts in a row nothing is sent until reset_timeouts.
    """

    def __init__(self, upnp: SonosUpnp, player_ip: str, port: int, logger: logging.Logger) -> None:
        """
        Initialize; the speaker's description is read on first use.

        :param upnp: The UPnP of all speakers.
        :param player_ip: The speaker's IP address.
        :param port: The port of the speaker's UPnP services.
        :param logger: The player's logger.
        """
        self._upnp = upnp
        self._logger = logger
        self.player_ip = player_ip
        self.location = f"http://{player_ip}:{port}/xml/device_description.xml"
        self._device: UpnpDevice | None = None
        self._device_lock = asyncio.Lock()
        self._timeouts = 0
        # by service type
        self._subscriptions: dict[str, _Subscription] = {}
        # one subscribe/renew at a time
        self._events_lock = asyncio.Lock()

    @property
    def follows(self) -> bool:
        """Return whether the RenderingControl events come in: false until the first arrived."""
        subscription = self._subscriptions.get(RENDERING_CONTROL_SERVICE)
        return subscription is not None and subscription.live

    @property
    def answers(self) -> bool:
        """Return whether requests are sent to the speaker."""
        return self._timeouts < UPNP_TIMEOUT_LIMIT

    def reset_timeouts(self) -> None:
        """Send requests again, e.g. after the speaker reconnected."""
        self._timeouts = 0

    async def call(self, service_type: str, action: str, **arguments: Any) -> Mapping[str, Any]:
        """
        Call a UPnP action of the speaker and return its output arguments.

        Raises one of UPNP_ERRORS when the speaker lacks it or does not answer.

        :param service_type: The service, e.g. urn:schemas-upnp-org:service:RenderingControl:1.
        :param action: The action, e.g. GetBass.
        :param arguments: The input arguments as Python values.
        """
        service = await self._service(service_type)
        if not service.has_action(action):
            msg = f"{self.location} has no {action}"
            raise UpnpError(msg)
        return await self._counting_timeouts(service.action(action).async_call(**arguments))

    async def rendering_control(self, action: str, **arguments: Any) -> Mapping[str, Any]:
        """
        Call a RenderingControl action (of instance 0) of the speaker.

        :param action: The action, e.g. SetBass.
        :param arguments: The input arguments other than InstanceID.
        """
        return await self.call(RENDERING_CONTROL_SERVICE, action, InstanceID=0, **arguments)

    async def read_external_track(self) -> ExternalTrack | None:
        """
        Read what the speaker plays from a URL that was loaded over UPnP.

        Raises one of UPNP_ERRORS when the speaker does not answer.
        """
        info = await self.call(AV_TRANSPORT_SERVICE, "GetPositionInfo", InstanceID=0)
        return parse_external_track(info)

    async def follow(self, on_change: ChangeCallback, service_types: Sequence[str]) -> None:
        """
        Subscribe to the events of services of the speaker, or renew the subscriptions when due.

        A subscription that fails is tried again on the next call.

        :param on_change: Called with the state variables an event changed.
        :param service_types: The services to follow, e.g. RENDERING_CONTROL_SERVICE.
        """
        async with self._events_lock:
            for service_type in service_types:
                if (subscription := self._subscriptions.get(service_type)) is None:
                    await self._subscribe(service_type, on_change)
                elif subscription.renew_at <= time.time():
                    await self._renew(subscription)

    async def unfollow(self) -> None:
        """End the subscriptions; a speaker that is gone keeps them until they run out."""
        async with self._events_lock:
            subscriptions = list(self._subscriptions.values())
            self._subscriptions.clear()
            for subscription in subscriptions:
                try:
                    await self._counting_timeouts(
                        self._upnp.event_handler.async_unsubscribe(subscription.service)
                    )
                except UPNP_ERRORS as err:
                    self._logger.debug(
                        "Ending the %s events of %s failed: %r",
                        subscription.service.service_type,
                        self.location,
                        err,
                    )

    async def _counting_timeouts[T](self, request: Awaitable[T]) -> T:
        if not self.answers:
            if asyncio.iscoroutine(request):
                request.close()
            msg = f"{self.location} does not answer"
            raise UpnpError(msg)
        try:
            result = await request
        except TimeoutError:
            self._timeouts += 1
            if self._timeouts == UPNP_TIMEOUT_LIMIT:
                self._logger.warning(
                    "%s does not answer over UPnP; its settings are left out until it reconnects",
                    self.location,
                )
            raise
        self._timeouts = 0
        return result

    async def _service(self, service_type: str) -> UpnpService:
        async with self._device_lock:
            if self._device is None:
                self._device = await self._counting_timeouts(
                    self._upnp.factory.async_create_device(self.location)
                )
        # e.g. RenderingControl sits in the MediaRenderer device embedded in the ZonePlayer
        if (service := self._device.find_service(service_type)) is None:
            msg = f"{self.location} has no {service_type}"
            raise UpnpError(msg)
        return service

    async def _subscribe(self, service_type: str, on_change: ChangeCallback) -> None:
        try:
            service = await self._service(service_type)
            subscription = _Subscription(service)
            service.on_event = lambda _service, variables: self._handle_event(
                subscription, variables, on_change
            )
            # set before subscribing: the first event can come in before the answer
            self._subscriptions[service_type] = subscription
            _, timeout = await self._counting_timeouts(
                self._upnp.event_handler.async_subscribe(
                    service, timeout=timedelta(seconds=EVENT_SUBSCRIPTION_TIMEOUT)
                )
            )
        except UPNP_ERRORS as err:
            self._subscriptions.pop(service_type, None)
            self._logger.debug(
                "Subscribing to the %s events of %s failed: %r", service_type, self.location, err
            )
            return
        subscription.renew_at = time.time() + timeout.total_seconds() / 2
        self._logger.debug("Subscribed to the %s events of %s", service_type, self.location)

    async def _renew(self, subscription: _Subscription) -> None:
        service_type = subscription.service.service_type
        try:
            _, timeout = await self._counting_timeouts(
                self._upnp.event_handler.async_resubscribe(
                    subscription.service, timeout=timedelta(seconds=EVENT_SUBSCRIPTION_TIMEOUT)
                )
            )
        except UPNP_ERRORS as err:
            # lost: made again on the next follow
            self._subscriptions.pop(service_type, None)
            self._logger.debug(
                "Renewing the %s events of %s failed: %r", service_type, self.location, err
            )
            return
        subscription.renew_at = time.time() + timeout.total_seconds() / 2

    def _handle_event(
        self,
        subscription: _Subscription,
        variables: Sequence[UpnpStateVariable[Any]],
        on_change: ChangeCallback,
    ) -> None:
        if self._subscriptions.get(subscription.service.service_type) is not subscription:
            # ended, or made again since
            return
        if not subscription.live:
            self._logger.debug(
                "%s events of %s come in", subscription.service.service_type, self.location
            )
            subscription.live = True
        changes: dict[str, str] = {}
        for variable in variables:
            if variable.name == "LastChange":
                changes.update(parse_last_change(variable.upnp_value))
            else:
                changes[variable.name] = variable.upnp_value
        if changes:
            on_change(changes)


@dataclass(frozen=True)
class ExternalTrack:
    """What a speaker reports over UPnP about a URL it plays."""

    uri: str
    title: str
    artist: str | None = None
    album: str | None = None
    duration: int | None = None
    # the path on the speaker itself, e.g. /getaa?u=...
    art_path: str | None = None


def parse_external_track(position_info: Mapping[str, Any]) -> ExternalTrack | None:
    """
    Parse the output of an AVTransport GetPositionInfo into the track it describes.

    The title falls back to the file name of the URL. Malformed metadata is ignored.
    None when the speaker reports no URL.

    :param position_info: The output arguments of GetPositionInfo.
    """
    uri = str(position_info.get("TrackURI") or "").strip()
    if not uri:
        return None
    fields: dict[str, str] = {}
    res_duration: str | None = None
    didl = position_info.get("TrackMetaData")
    if isinstance(didl, str) and didl.strip() and didl.strip() != "NOT_IMPLEMENTED":
        try:
            root = DefusedET.fromstring(didl)
        except DefusedET.ParseError, ValueError:
            root = None
        if root is not None:
            for element in root.iter():
                name = element.tag.rsplit("}", 1)[-1]
                if name == "res":
                    res_duration = element.get("duration")
                elif element.text and element.text.strip():
                    fields.setdefault(name, element.text.strip())
    title = fields.get("title") or unquote(urlsplit(uri).path.rsplit("/", 1)[-1]) or uri
    return ExternalTrack(
        uri=uri,
        title=title,
        artist=fields.get("creator"),
        album=fields.get("album"),
        duration=_parse_upnp_duration(position_info.get("TrackDuration"))
        or _parse_upnp_duration(res_duration),
        art_path=fields.get("albumArtURI"),
    )


def _parse_upnp_duration(value: object) -> int | None:
    """Return a UPnP H:MM:SS duration in seconds, None when it is absent or zero."""
    if not isinstance(value, str):
        return None
    parts = value.split(".")[0].split(":")
    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        return None
    if len(numbers) != 3:
        return None
    hours, minutes, seconds = numbers
    return (hours * 3600 + minutes * 60 + seconds) or None


def parse_last_change(last_change_xml: str | None) -> dict[str, str]:
    """
    Parse a RenderingControl LastChange event into {state variable: value}.

    A variable of a single channel other than Master is named with it, e.g. Volume_LF.
    Malformed or empty XML yields an empty dict.

    :param last_change_xml: The LastChange event XML.
    """
    if not last_change_xml or not last_change_xml.strip():
        return {}
    try:
        root = DefusedET.fromstring(last_change_xml)
    except DefusedET.ParseError, ValueError:
        return {}
    changes: dict[str, str] = {}
    for element in root.iter():
        if (value := element.get("val")) is None:
            continue
        name = element.tag.rsplit("}", 1)[-1]
        if (channel := element.get("channel")) and channel != "Master":
            name = f"{name}_{channel}"
        changes[name] = value
    return changes


@dataclass
class _Subscription:
    """The events of one service of a speaker."""

    # kept here because the event handler holds the service only weakly
    service: UpnpService
    renew_at: float = float("inf")
    # false until its first event came in: events may not reach MA at all
    live: bool = False
