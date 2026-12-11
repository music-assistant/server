"""Apple Music API client."""

from __future__ import annotations

import functools
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import TYPE_CHECKING, Any, Concatenate, cast

from aiohttp import ClientConnectionError, ClientPayloadError, ClientTimeout
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)

from music_assistant.helpers.json import json_loads
from music_assistant.helpers.throttle_retry import (
    ThrottlerManager,
    is_rate_limit_error,
    throttle_with_retries,
)

from .helpers.request_counter import RequestCounter, endpoint_family
from .helpers.utils import is_library_id, translate_media_type_to_apple_type

if TYPE_CHECKING:
    from .provider import AppleMusicProvider

_APPLE_API_BASE = "https://api.music.apple.com/v1"

_LIBRARY_PAGE_SIZE = 100

# A page Apple keeps failing on is fetched again in these slices, down to single items.
_PAGE_SLICE_SIZES = (25, 5, 1)

_PAGE_TRUNCATION_RETRIES = 3


def _retry_transient_transport_errors[ClientT, **P, R](
    func: Callable[Concatenate[ClientT, P], Awaitable[R]],
) -> Callable[Concatenate[ClientT, P], Awaitable[R]]:
    """
    Convert transient aiohttp transport errors into the retryable error type.

    A dropped connection or truncated body raises an ``aiohttp.ClientError`` (or
    ``TimeoutError``) rather than an HTTP status, so it would otherwise bypass the
    status-based retry handling. ``ClientResponseError`` (raised by
    ``raise_for_status`` for genuine 4xx/5xx) is deliberately not caught here.
    """

    @functools.wraps(func)
    async def wrapper(self: ClientT, /, *args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await func(self, *args, **kwargs)
        except (ClientConnectionError, ClientPayloadError, TimeoutError) as err:
            raise ResourceTemporarilyUnavailable(
                f"Transient transport error calling Apple Music: {type(err).__name__}: {err}"
            ) from err

    return wrapper


def _count_attempts[**P, R](
    func: Callable[Concatenate[AppleMusicAPIClient, str, P], Awaitable[R]],
) -> Callable[Concatenate[AppleMusicAPIClient, str, P], Awaitable[R]]:
    """Count every request attempt and every 429 against its endpoint family."""

    @functools.wraps(func)
    async def wrapper(
        self: AppleMusicAPIClient, endpoint: str, /, *args: P.args, **kwargs: P.kwargs
    ) -> R:
        family = endpoint_family(endpoint, kwargs)
        self.request_counter.record(family, "attempts")
        try:
            return await func(self, endpoint, *args, **kwargs)
        except RateLimited:
            self.request_counter.record(family, "rate_limited")
            raise

    return wrapper


def _count_retries_exhausted[**P, R](
    func: Callable[Concatenate[AppleMusicAPIClient, str, P], Awaitable[R]],
) -> Callable[Concatenate[AppleMusicAPIClient, str, P], Awaitable[R]]:
    """Count every request that ended in RetriesExhausted, including one skipped by a cooldown."""

    @functools.wraps(func)
    async def wrapper(
        self: AppleMusicAPIClient, endpoint: str, /, *args: P.args, **kwargs: P.kwargs
    ) -> R:
        try:
            return await func(self, endpoint, *args, **kwargs)
        except RetriesExhausted:
            self.request_counter.record(endpoint_family(endpoint, kwargs), "retries_exhausted")
            raise

    return wrapper


def _raise_on_auth_error(status: int, endpoint: str) -> None:
    """
    Raise LoginFailed when Apple rejected our credentials.

    On catalog endpoints the message blames the app token, since those requests carry no
    user token. Elsewhere it names both tokens.

    :param status: The HTTP status code returned by Apple.
    :param endpoint: The endpoint that was called, used in the error message.
    """
    if status not in (401, 403):
        return
    if endpoint.startswith("catalog/"):
        raise LoginFailed(
            f"Apple Music denied access to {endpoint}: the app token is invalid or expired"
        )
    raise LoginFailed(
        f"Apple Music denied access to {endpoint}: the account needs to be signed in again, "
        "or the app token is invalid"
    )


def _match_language_tag(locale: str, supported_tags: list[str]) -> str | None:
    """Return the storefront language tag closest to the locale, if any."""
    # Apple ignores a valid tag the storefront lacks, but rejects a malformed one with a 400.
    language = locale.split("-", maxsplit=1)[0].lower()
    for tag in supported_tags:
        if tag.lower() == locale.lower():
            return tag
    for tag in supported_tags:
        if tag.split("-")[0].lower() == language:
            return tag
    return None


class AppleMusicAPIClient:
    """Handles all HTTP communication with the Apple Music API."""

    # period=0.25 -> 4 req/s. Apple throttles per developer account, so 429s follow the
    # fleet-wide load on the bundled token, not our rate - and they clear within a second.
    # 8 attempts keep the 1/2/4/8/16/32/64s ladder spanning ~2 minutes, so a sustained
    # throttle (or outage) is still ridden out instead of failing the request in ~15s.
    # Background work fails fast instead: a failed sync just waits for its next run, while
    # each of its retries re-arms the cooldown that holds back user requests.
    throttler = ThrottlerManager(
        rate_limit=1,
        period=0.25,
        retry_attempts=8,
        initial_backoff=1,
        low_priority_retry_attempts=3,
    )

    def __init__(self, provider: AppleMusicProvider) -> None:
        """Initialize the API client."""
        self.provider = provider
        self.logger = provider.logger
        self.request_counter = RequestCounter()
        self._language: str | None = None

    @_count_retries_exhausted
    @throttle_with_retries
    @_retry_transient_transport_errors
    @_count_attempts
    async def get_data(self, endpoint: str, /, **kwargs: Any) -> dict[str, Any]:
        """GET data from the Apple Music API."""
        url = f"{_APPLE_API_BASE}/{endpoint}"
        if self._language and "l" not in kwargs:
            kwargs = {**kwargs, "l": self._language}
        async with (
            self.provider.mass.http_session.get(
                url,
                headers=self._headers_for(endpoint),
                params=kwargs,
                ssl=True,
                timeout=ClientTimeout(total=120),
            ) as response,
        ):
            _raise_on_auth_error(response.status, endpoint)
            if response.status == 404 and "limit" in kwargs and "offset" in kwargs:
                return {}
            if response.status == 404:
                raise MediaNotFoundError(f"{endpoint} not found")
            if response.status == 504:
                self.provider.logger.debug(
                    "Apple Music API Timeout: url=%s, params=%s, response_headers=%s",
                    url,
                    kwargs,
                    response.headers,
                )
                raise ResourceTemporarilyUnavailable("Apple Music API Timeout")
            if response.status == 429:
                self.provider.logger.debug(
                    "Apple Music Rate Limiter on %s. Headers: %s", endpoint, response.headers
                )
                raise RateLimited("Apple Music Rate Limiter")
            if response.status == 500:
                # Apple 500s are typically transient; retry rather than abort the whole sync.
                raise ResourceTemporarilyUnavailable(
                    "Unexpected server error when calling Apple Music"
                )
            response.raise_for_status()
            return cast("dict[str, Any]", await response.json(loads=json_loads))

    @_count_retries_exhausted
    @throttle_with_retries
    @_count_attempts
    async def delete_data(self, endpoint: str, /, data: Any = None, **kwargs: Any) -> None:
        """DELETE data from the Apple Music API."""
        url = f"{_APPLE_API_BASE}/{endpoint}"
        async with (
            self.provider.mass.http_session.delete(
                url,
                headers=self._headers_for(endpoint),
                params=kwargs,
                json=data,
                ssl=True,
                timeout=ClientTimeout(total=120),
            ) as response,
        ):
            _raise_on_auth_error(response.status, endpoint)
            if response.status == 404:
                raise MediaNotFoundError(f"{endpoint} not found")
            if response.status == 429:
                self.provider.logger.debug(
                    "Apple Music Rate Limiter on %s. Headers: %s", endpoint, response.headers
                )
                raise RateLimited("Apple Music Rate Limiter")
            response.raise_for_status()

    @_count_retries_exhausted
    @throttle_with_retries
    @_count_attempts
    async def put_data(self, endpoint: str, /, data: Any = None, **kwargs: Any) -> dict[str, Any]:
        """PUT data to the Apple Music API."""
        url = f"{_APPLE_API_BASE}/{endpoint}"
        async with (
            self.provider.mass.http_session.put(
                url,
                headers=self._headers_for(endpoint),
                params=kwargs,
                json=data,
                ssl=True,
                timeout=ClientTimeout(total=120),
            ) as response,
        ):
            _raise_on_auth_error(response.status, endpoint)
            if response.status == 404:
                raise MediaNotFoundError(f"{endpoint} not found")
            if response.status == 429:
                self.provider.logger.debug(
                    "Apple Music Rate Limiter on %s. Headers: %s", endpoint, response.headers
                )
                raise RateLimited("Apple Music Rate Limiter")
            response.raise_for_status()
            if response.content_length:
                return cast("dict[str, Any]", await response.json(loads=json_loads))
            return {}

    @_count_retries_exhausted
    @throttle_with_retries
    @_count_attempts
    async def post_data(self, endpoint: str, /, data: Any = None, **kwargs: Any) -> dict[str, Any]:
        """POST data to the Apple Music API."""
        url = f"{_APPLE_API_BASE}/{endpoint}"
        async with (
            self.provider.mass.http_session.post(
                url,
                headers=self._headers_for(endpoint),
                params=kwargs,
                json=data,
                ssl=True,
                timeout=ClientTimeout(total=120),
            ) as response,
        ):
            _raise_on_auth_error(response.status, endpoint)
            if response.status == 404:
                raise MediaNotFoundError(f"{endpoint} not found")
            if response.status == 429:
                self.provider.logger.debug(
                    "Apple Music Rate Limiter on %s. Headers: %s", endpoint, response.headers
                )
                raise RateLimited("Apple Music Rate Limiter")
            response.raise_for_status()
            return cast("dict[str, Any]", await response.json(loads=json_loads))

    async def iter_all_items(
        self,
        endpoint: str,
        key: str = "data",
        page_size: int = _LIBRARY_PAGE_SIZE,
        media_type: MediaType | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[dict[str, Any]]:
        """
        Yield items from a paged list one page at a time.

        Unlike :meth:`get_all_items`, this never holds the full result set in memory, so it is
        safe for very large listings (e.g. a 100k-track Apple Music library).

        :param endpoint: The paged endpoint to list.
        :param key: The key of the items in each page.
        :param page_size: The number of items to request per page.
        :param media_type: The media type of a library sync listing. When given, a page Apple
            keeps failing on only loses the items Apple cannot serve, each reported as skipped
            to the sync, instead of aborting the listing.
        """
        offset = 0
        while True:
            kwargs["limit"] = page_size
            kwargs["offset"] = offset
            try:
                result = await self._get_page(endpoint, key, offset, kwargs)
            except RetriesExhausted as err:
                if media_type is None:
                    raise
                result = await self._get_page_in_slices(
                    endpoint, key, offset, page_size, media_type, kwargs, err
                )
            if key not in result:
                # offset 0 only: empty collection or 404. _get_page raises on mid-list truncation.
                break
            for item in result[key]:
                yield item
            if not result.get("next"):
                break
            offset += page_size

    async def get_all_items(
        self, endpoint: str, key: str = "data", **kwargs: Any
    ) -> list[dict[str, Any]]:
        """Get all items from a paged list."""
        return [item async for item in self.iter_all_items(endpoint, key, **kwargs)]

    async def get_user_storefront(self) -> str:
        """Return the user's storefront identifier."""
        locale = self.provider.mass.metadata.locale.replace("_", "-")
        language = locale.split("-")[0]
        result = await self.get_data("me/storefront", l=language)
        storefront = result["data"][0]
        self._language = _match_language_tag(
            locale, storefront["attributes"].get("supportedLanguageTags", [])
        )
        return cast("str", storefront["id"])

    async def get_ratings(self, item_ids: list[str], media_type: MediaType) -> dict[str, bool]:
        """
        Return the rating of each of the given items.

        True is a thumbs up, False a thumbs down; an item without a rating is absent.

        :param item_ids: The Apple Music item ids to look up.
        :param media_type: Media type of the items.
        """
        if media_type == MediaType.ARTIST:
            raise NotImplementedError(
                "Ratings are not available for artist in the Apple Music API."
            )
        if not item_ids:
            return {}
        apple_type = translate_media_type_to_apple_type(media_type)
        endpoint = apple_type if not is_library_id(item_ids[0]) else f"library-{apple_type}"
        max_ids_per_request = 200
        results: dict[str, bool] = {}
        for i in range(0, len(item_ids), max_ids_per_request):
            batch_ids = item_ids[i : i + max_ids_per_request]
            response = await self.get_data(
                f"me/ratings/{endpoint}",
                ids=",".join(batch_ids),
            )
            results.update(
                {
                    item["id"]: bool(item["attributes"].get("value", False) == 1)
                    for item in response.get("data", [])
                }
            )
        return results

    async def _get_page(
        self, endpoint: str, key: str, offset: int, kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Fetch a single page of a paged listing, recovering from transient truncation.

        Apple returns ``{}`` (HTTP 404) for a paged request that yields no payload. On the
        first page (offset 0) that legitimately means an empty collection. Mid-pagination
        (offset > 0, reached only after a prior page promised more via ``next``) it means a
        transient truncation; accepting it would drop still-present items and trigger
        spurious deletions, so re-fetch the same page a bounded number of times before
        surfacing the failure.
        """
        result = await self.get_data(endpoint, **kwargs)
        if key in result or offset == 0:
            return result
        for _ in range(_PAGE_TRUNCATION_RETRIES):
            result = await self.get_data(endpoint, **kwargs)
            if key in result:
                return result
        raise ResourceTemporarilyUnavailable(
            f"Incomplete paged listing for {endpoint} at offset {offset}"
        )

    async def _get_page_in_slices(
        self,
        endpoint: str,
        key: str,
        offset: int,
        page_size: int,
        media_type: MediaType,
        kwargs: dict[str, Any],
        page_error: RetriesExhausted,
    ) -> dict[str, Any]:
        """Fetch a page Apple keeps failing on in slices, skipping the items it cannot serve."""
        self.logger.warning(
            "Apple Music keeps failing on %s at offset %s, fetching that page in smaller slices",
            endpoint,
            offset,
        )
        # a lean request fails too during an outage or a lasting rate limit, which should
        # abort the listing instead
        total = int((await self.get_data(endpoint, limit=1))["meta"]["total"])
        end = min(offset + page_size, total)
        # a full page without a single servable slice points to a wider problem than a few songs
        full_page_error = page_error if end - offset == page_size else None
        items = await self._get_slices(
            endpoint, key, offset, end, media_type, kwargs, full_page_error
        )
        return {key: items, "next": end < total}

    async def _get_slices(
        self,
        endpoint: str,
        key: str,
        start: int,
        end: int,
        media_type: MediaType,
        kwargs: dict[str, Any],
        all_failed_error: RetriesExhausted | None = None,
    ) -> list[dict[str, Any]]:
        """Return the items from start to end in smaller slices, skipping those Apple cannot serve."""
        size = next((size for size in _PAGE_SLICE_SIZES if size < end - start), 1)
        bounds = [(s, min(s + size, end)) for s in range(start, end, size)]
        results = [await self._get_slice(endpoint, key, s, e, kwargs) for s, e in bounds]
        if all_failed_error and not any(key in result for result in results):
            raise all_failed_error
        items: list[dict[str, Any]] = []
        for (slice_start, slice_end), result in zip(bounds, results, strict=True):
            if key in result:
                items += result[key]
            elif slice_end - slice_start > 1:
                items += await self._get_slices(
                    endpoint, key, slice_start, slice_end, media_type, kwargs
                )
            else:
                self.provider.report_skipped_sync_item(
                    media_type,
                    None,
                    ResourceTemporarilyUnavailable(
                        f"Apple Music cannot serve {endpoint} at offset {slice_start}"
                    ),
                )
        return items

    async def _get_slice(
        self, endpoint: str, key: str, start: int, end: int, kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        """Return one slice of a paged listing, or an empty dict when Apple keeps failing on it."""
        try:
            return await self._get_page(
                endpoint, key, start, {**kwargs, "limit": end - start, "offset": start}
            )
        except RetriesExhausted as err:
            if is_rate_limit_error(err):
                raise
            return {}

    def _headers_for(self, endpoint: str) -> dict[str, str]:
        """Return the auth headers for a request to the given endpoint."""
        headers = {"Authorization": f"Bearer {self.provider.music_app_token}"}
        # Without the user token, all installs share one Akamai cache variant per catalog URL
        if not endpoint.startswith("catalog/"):
            headers["Music-User-Token"] = cast("str", self.provider.music_user_token)
        return headers
