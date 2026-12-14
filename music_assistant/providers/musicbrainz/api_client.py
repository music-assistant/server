"""MusicBrainz API client."""

from __future__ import annotations

import asyncio
import functools
import logging
import re
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.enums import MediaType
from music_assistant_models.errors import RateLimited, ResourceTemporarilyUnavailable

from music_assistant.constants import MASS_USER_AGENT
from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.json import json_loads
from music_assistant.helpers.throttle_retry import (
    ThrottlerManager,
    parse_retry_after,
    throttle_with_retries,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Coroutine, Mapping

    from music_assistant.controllers.provider_proxy.aggregate import AggregateEvidence
    from music_assistant.mass import MusicAssistant

MB_BASE_URL = "https://musicbrainz-mirror.music-assistant.io/ws/2"

# by request key, the lookups of an item's evidence the provider proxy's aggregate of each
# kind holds: the URL lookups, an album's barcode search and the first page of its release
# group's releases, and a track's ISRC lookup
_AGGREGATE_LOOKUPS: Final[dict[MediaType, re.Pattern[str]]] = {
    MediaType.ARTIST: re.compile(r"url\?inc=artist-rels&resource=.+"),
    MediaType.ALBUM: re.compile(
        r"url\?inc=release-rels&resource=.+|release\?limit=[^&]+&query=barcode:.+"
        r"|release\?inc=[^&]+&limit=[^&]+&release-group=[^&]+"
    ),
    MediaType.TRACK: re.compile(r"url\?inc=recording-rels&resource=.+|isrc/[^/?]+\?inc=[^&]+"),
}
_AGGREGATE_ENTITIES: Final = {
    MediaType.ARTIST: "artist",
    MediaType.ALBUM: "release",
    MediaType.TRACK: "recording",
}


class AggregateMissError(Exception):
    """A request the aggregate does not answer, inside a scope that only takes its answers."""


@dataclass(slots=True)
class _AggregateSession:
    """The provider proxy's aggregate of one item, asked for once on the first cache miss."""

    kind: MediaType
    evidence: AggregateEvidence
    services: tuple[str, ...]
    group_listing: bool = True
    asked: bool = False
    responses: Mapping[str, Any] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(frozen=True, slots=True)
class _AggregateScope:
    """The aggregate the requests in a block are answered from, if any, and whether only from it."""

    session: _AggregateSession | None
    aggregate_only: bool


_AGGREGATE_SCOPE: ContextVar[_AggregateScope | None] = ContextVar(
    "musicbrainz_aggregate_scope", default=None
)


def _retry_shared_aggregate_miss[**P, R](
    func: Callable[P, Awaitable[R]],
) -> Callable[P, Coroutine[Any, Any, R]]:
    """
    Call once more when AggregateMissError reaches a call outside an aggregate-only scope.

    Concurrent calls for one request share the fetch of the first call, made in that call's
    scope, so an aggregate-only one hands its AggregateMissError to every call that joined.
    """

    @functools.wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await func(*args, **kwargs)
        except AggregateMissError:
            if (scope := _AGGREGATE_SCOPE.get()) is not None and scope.aggregate_only:
                raise
            return await func(*args, **kwargs)

    return wrapper


class MusicBrainzAPIClient:
    """Thin HTTP client for the MusicBrainz API."""

    domain = "musicbrainz"
    throttler = ThrottlerManager(rate_limit=30, period=10)

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize the API client."""
        self.mass = mass
        self.logger = logging.getLogger(__name__)

    @_retry_shared_aggregate_miss
    @use_cache(86400 * 30)  # Cache for 30 days
    async def get_data(self, /, endpoint: str, **kwargs: str) -> Any:
        """
        Fetch data from the MusicBrainz API.

        Results are cached for 30 days.

        :param endpoint: API endpoint path (e.g. ``artist/123?inc=aliases``).
        :param kwargs: Additional query parameters forwarded as URL params.
        """
        return await self._fetch(endpoint, kwargs)

    @_retry_shared_aggregate_miss
    @use_cache(86400)  # a URL not linked to exactly one entity is asked again after a day
    async def get_url_data(self, /, resource: str, inc: str) -> Any:
        """
        Fetch what MusicBrainz links to a URL.

        A URL linked to exactly one entity is cached for 30 days; an unknown URL, or one linked
        to several entities, only for a day, so a link a user adds or removes on MusicBrainz
        is picked up the next day.

        :param resource: The URL to look up, e.g. ``https://www.deezer.com/artist/805``.
        :param inc: The relations to include, e.g. ``artist-rels``.
        """
        settled_key = f"settled_url_data.{inc}.{resource}"
        if (data := await self.mass.cache.get(settled_key, provider=self.domain)) is not None:
            return data
        data = await self._get_url_data(resource=resource, inc=inc)
        if len(url_relation_ids(data, inc.removesuffix("-rels"))) == 1:
            await self.mass.cache.set(
                key=settled_key, data=data, expiration=86400 * 30, provider=self.domain
            )
        else:
            await self.mass.cache.delete(settled_key, provider=self.domain)
        return data

    @_retry_shared_aggregate_miss
    @use_cache(86400 * 7)  # Cache for 7 days
    async def get_browse_data(self, /, endpoint: str, **kwargs: str) -> Any:
        """
        Fetch a listing from the MusicBrainz API that grows as the catalog does.

        Results are cached for 7 days, so a discography picks up new releases within a week.

        :param endpoint: API endpoint path (e.g. ``release-group``).
        :param kwargs: Additional query parameters forwarded as URL params.
        """
        return await self._fetch(endpoint, kwargs)

    async def fetch_data(self, /, endpoint: str, **kwargs: str) -> Any:
        """
        Fetch data from the MusicBrainz API without caching it.

        For a caller that caches what it derives from the answer instead.

        :param endpoint: API endpoint path (e.g. ``release``).
        :param kwargs: Additional query parameters forwarded as URL params.
        """
        return await self._fetch(endpoint, kwargs)

    @asynccontextmanager
    async def aggregate_scope(
        self,
        kind: MediaType,
        evidence: AggregateEvidence,
        services: Collection[str] = (),
        aggregate_only: bool = False,
        *,
        group_listing: bool = True,
    ) -> AsyncGenerator[None]:
        """
        Answer the requests within the block from the provider proxy's aggregate of one item.

        The proxy is asked once, on the first lookup of the item's evidence or of its own
        MusicBrainz id within the block that MA's own cache does not answer. A request the
        aggregate does not answer goes to MusicBrainz as usual.
        A block within a block for the same item shares its aggregate.

        :param kind: ARTIST, ALBUM or TRACK.
        :param evidence: The item's identifiers, in the order MA's own lookup uses them.
        :param services: Domains of the install's streaming providers.
        :param aggregate_only: Raise AggregateMissError for a request the aggregate and MA's
            own cache do not answer, instead of asking MusicBrainz.
        :param group_listing: Whether an album's aggregate includes the first page of its release
            group's releases.
        """
        active = _AGGREGATE_SCOPE.get()
        if (
            active
            and active.session
            and (active.session.kind, active.session.evidence)
            == (
                kind,
                evidence,
            )
        ):
            session = active.session
            aggregate_only = aggregate_only or active.aggregate_only
        else:
            session = _AggregateSession(
                kind, evidence, tuple(services), group_listing=group_listing
            )
        token = _AGGREGATE_SCOPE.set(_AggregateScope(session, aggregate_only))
        try:
            yield
        finally:
            _AGGREGATE_SCOPE.reset(token)

    @asynccontextmanager
    async def aggregate_only(self) -> AsyncGenerator[None]:
        """
        Answer the requests within the block only from MA's own cache and the active aggregate.

        A request neither answers raises AggregateMissError, and nothing is sent to MusicBrainz.
        """
        active = _AGGREGATE_SCOPE.get()
        token = _AGGREGATE_SCOPE.set(_AggregateScope(active.session if active else None, True))
        try:
            yield
        finally:
            _AGGREGATE_SCOPE.reset(token)

    async def _get_url_data(self, /, resource: str, inc: str) -> Any:
        """Fetch what MusicBrainz links to a URL, without caching."""
        return await self._fetch("url", {"resource": resource, "inc": inc})

    async def _fetch(self, endpoint: str, params: dict[str, str]) -> Any:
        """
        Return the answer to one request: from the active aggregate, or from MusicBrainz.

        :raises AggregateMissError: The aggregate does not answer the request, and the scope
            takes no other answer.
        """
        if (scope := _AGGREGATE_SCOPE.get()) is None:
            return await self._throttled_request(endpoint, **params)
        key = request_key(endpoint, params)
        if (session := scope.session) is not None:
            responses = (
                await self._aggregate_responses(session)
                if _asks_for_aggregate(session, key)
                else session.responses
            )
            if responses is not None and key in responses:
                return responses[key]
        if scope.aggregate_only:
            raise AggregateMissError(key)
        return await self._throttled_request(endpoint, **params)

    async def _aggregate_responses(self, session: _AggregateSession) -> Mapping[str, Any] | None:
        """Return the mirror's answers the aggregate holds, asking the proxy on first use."""
        async with session.lock:
            if not session.asked:
                session.asked = True
                answer = await self.mass.provider_proxy.aggregate(
                    session.kind,
                    session.evidence,
                    session.services,
                    group_listing=session.group_listing,
                )
                session.responses = answer.responses if answer else None
        return session.responses

    @throttle_with_retries
    async def _throttled_request(self, /, endpoint: str, **params: str) -> Any:
        """Perform one request against the MusicBrainz API, through the throttler."""
        return await self._request(endpoint, **params)

    async def _request(self, endpoint: str, **params: str) -> Any:
        """Perform one request against the MusicBrainz API and return its JSON body."""
        url = f"{MB_BASE_URL}/{endpoint}"
        headers = {"User-Agent": MASS_USER_AGENT}
        params["fmt"] = "json"
        async with self.mass.http_session.get(url, headers=headers, params=params) as response:
            # handle rate limiter
            if response.status == 429:
                backoff_time = parse_retry_after(response.headers.get("Retry-After"))
                raise RateLimited("Rate Limiter", backoff_time=backoff_time)
            # handle temporary server error
            if response.status in (502, 503):
                raise ResourceTemporarilyUnavailable(backoff_time=30)
            # handle 404 not found
            if response.status in (400, 401, 404):
                return None
            response.raise_for_status()
            return await response.json(loads=json_loads)


def request_key(endpoint: str, params: Mapping[str, str]) -> str:
    """
    Return the key the provider proxy's aggregate holds the answer to a request under.

    :param endpoint: API endpoint path, with any inline query (e.g. ``artist/123?inc=aliases``).
    :param params: The request's other query parameters.
    """
    path, _, inline_query = endpoint.partition("?")
    pairs = [pair.partition("=")[::2] for pair in inline_query.split("&") if pair]
    pairs += params.items()
    return f"{path}?" + "&".join(
        f"{name}={value}" for name, value in sorted(pairs) if name != "fmt"
    )


def url_relation_ids(url_data: Any, entity: str) -> set[str]:
    """
    Return the ids of the entities of one kind a MusicBrainz URL lookup links the URL to.

    :param url_data: The answer of a URL lookup, None for a URL MusicBrainz does not know.
    :param entity: The kind of entity, e.g. ``artist``, ``release`` or ``recording``.
    """
    if not url_data:
        return set()
    return {
        target["id"]
        for relation in url_data.get("relations", [])
        if not relation.get("ended") and (target := relation.get(entity)) and target.get("id")
    }


def _asks_for_aggregate(session: _AggregateSession, key: str) -> bool:
    """
    Return whether a request MA's own cache does not answer asks for the aggregate.

    Only a lookup of the item's evidence or the details of its own MusicBrainz id do. The
    aggregate also holds the details of what those lookups find, but MA only asks for those
    after the lookups, which then asked for the aggregate unless MA's own cache held them.

    :param session: The aggregate of the active scope.
    :param key: The request key.
    """
    if (lookups := _AGGREGATE_LOOKUPS.get(session.kind)) is None:
        return False
    if lookups.fullmatch(key):
        return True
    if not (mbid := session.evidence.mbid):
        return False
    return key.lower().startswith(f"{_AGGREGATE_ENTITIES[session.kind]}/{mbid.lower()}?")
