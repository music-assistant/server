"""HTTP client for the BookOrbit API (API key or JWT access token + refresh cookie)."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from aiohttp import (
    ClientError,
    ClientResponse,
    ClientResponseError,
    ClientSession,
    ClientTimeout,
    DummyCookieJar,
)
from music_assistant_models.errors import LoginFailed

from music_assistant.helpers.aiohttp_client import create_clientsession
from music_assistant.providers.bookorbit.constants import (
    AIOHTTP_TIMEOUT,
    API_PREFIX,
    AUDIO_FORMATS,
)
from music_assistant.providers.bookorbit.helpers import normalize_base_url

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(__name__)

REFRESH_COOKIE = "refresh_token"
ERROR_CODE_API_KEY_READ_ONLY = "API_KEY_READ_ONLY"
QUERY_PAGE_SIZE = 100
QUERY_MAX_PAGES = 1000  # safety bound against a server that ignores paging
_ITEM_KEYS = ("items", "content", "data", "books", "results")


class BookOrbitIncompleteError(Exception):
    """Raised when pagination hits the safety bound before the full result set."""


class BookOrbitReadOnlyKeyError(Exception):
    """Raised when BookOrbit rejects a write because the API key is read-only."""


class BookOrbitClient:
    """Async client for the BookOrbit ``/api/v1`` endpoints."""

    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        verify_ssl: bool = True,
        session: ClientSession | None = None,
        *,
        api_key: str | None = None,
        owns_session: bool | None = None,
        mass: MusicAssistant | None = None,
    ) -> None:
        """
        Initialize the client.

        :param base_url: BookOrbit server URL.
        :param username: Login username (used when ``api_key`` is not set).
        :param password: Login password (used when ``api_key`` is not set).
        :param verify_ssl: Whether to verify TLS certificates.
        :param session: Optional HTTP session; when omitted one is created on first use.
        :param api_key: Optional BookOrbit API key (v3.8+); takes precedence over
            username/password login when set.
        :param owns_session: Whether :meth:`close` should close ``session`` (default: own
            when ``session`` is omitted).
        :param mass: Music Assistant instance used to build an owned MA HTTP session.
        """
        self._session = session
        self._owns_session = session is None if owns_session is None else owns_session
        self._mass = mass
        self.base_url = normalize_base_url(base_url)
        self.username = username
        self.password = password
        normalized_api_key = api_key.strip() if isinstance(api_key, str) else ""
        self.api_key: str | None = normalized_api_key or None
        self.verify_ssl = verify_ssl
        self.access_token: str | None = None
        self.refresh_token: str | None = None
        self._auth_lock = asyncio.Lock()

    @property
    def session(self) -> ClientSession:
        """Return the HTTP session (created on first use when owned)."""
        if self._session is None or (self._owns_session and self._session.closed):
            if self._mass is None:
                # Never construct a bare ClientSession: it bypasses MA proxy/UA/resolver.
                raise RuntimeError(
                    "BookOrbitClient requires an injected session or Music Assistant mass"
                )
            # Isolate the refresh cookie; use MA's connector/UA/proxy.
            self._session = create_clientsession(
                self._mass,
                verify_ssl=self.verify_ssl,
                cookie_jar=DummyCookieJar(),
                timeout=AIOHTTP_TIMEOUT,
            )
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        """Close the session if it is owned by this client."""
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()

    async def login(self) -> None:
        """Authenticate via API key verification or username/password login."""
        async with self._auth_lock:
            if self.api_key:
                await self._verify_api_key()
            else:
                await self._login()

    async def refresh(self) -> bool:
        """Refresh the access token using the refresh cookie."""
        if self.api_key:
            return False
        async with self._auth_lock:
            return await self._refresh()

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """
        Make an authenticated request, refreshing once on HTTP 401 when using JWT auth.

        :param method: HTTP method.
        :param path: Absolute path or URL under the BookOrbit API.
        :returns: Parsed JSON, response bytes, or ``None``.
        :raises LoginFailed: If authentication fails or is rejected after retry.
        """
        await self._ensure_token()
        token = self.access_token
        status, data = await self._send(method, path, **kwargs)
        if status != 401:
            return data
        if self.api_key:
            raise LoginFailed(f"{method} {path}: HTTP 401 (API key rejected)")
        await self._reauthenticate(token)
        status, data = await self._send(method, path, **kwargs)
        if status == 401:
            raise LoginFailed(f"{method} {path}: HTTP 401 after re-authentication")
        return data

    async def list_libraries(self) -> list[dict[str, Any]]:
        """Return all libraries."""
        data = await self.request("GET", f"{API_PREFIX}/libraries")
        # A 200 ``{}`` must not look like a successful empty library list (that
        # would publish an empty catalog and drive sync deletions).
        if not isinstance(data, list):
            raise BookOrbitIncompleteError(
                "BookOrbit library list returned an unsupported payload."
            )
        return data

    async def query_audiobooks(self, *, library_id: int | None = None) -> list[dict[str, Any]]:
        """
        Return all audio-format books.

        :param library_id: When set, limit the query to that library.
        """
        if library_id is not None:
            query_path = f"{API_PREFIX}/libraries/{library_id}/books"
        else:
            query_path = f"{API_PREFIX}/books/query"

        async def _fetch_page(page: int) -> Any:
            return await self.request("POST", query_path, json=self._build_query(page))

        return await self._paginate_all(_fetch_page, what="audiobook query")

    async def get_book(self, book_id: int) -> dict[str, Any]:
        """Return a single book detail payload."""
        return await self.request("GET", f"{API_PREFIX}/books/{book_id}")  # type: ignore[no-any-return]

    async def search_books(self, query: str) -> list[dict[str, Any]]:
        """Search books by query string."""
        return await self._search("books/search", query)

    async def list_authors(self) -> list[dict[str, Any]]:
        """Return all authors, including photo fields when present."""

        async def _fetch_page(page: int) -> Any:
            return await self.request(
                "GET",
                f"{API_PREFIX}/authors",
                params={"page": page, "size": QUERY_PAGE_SIZE},
            )

        return await self._paginate_all(_fetch_page, what="author list")

    async def search_authors(self, query: str) -> list[dict[str, Any]]:
        """Search authors in the catalog."""
        return await self._search("metadata/authors", query)

    async def search_narrators(self, query: str) -> list[dict[str, Any]]:
        """Search narrators in the catalog."""
        return await self._search("metadata/narrators", query)

    async def get_audio_progress(self, book_id: int) -> dict[str, Any] | None:
        """Return legacy audio progress for a book, or ``None`` if absent."""
        try:
            data = await self.request("GET", f"{API_PREFIX}/books/{book_id}/audio-progress")
        except ClientResponseError as err:
            if err.status == 404:
                return None
            raise
        return data or None

    async def upsert_audio_progress(
        self,
        book_id: int,
        *,
        percentage: float,
        current_file_id: int,
        position_seconds: float,
    ) -> None:
        """Create or update legacy audio progress for a book."""
        await self.request(
            "PATCH",
            f"{API_PREFIX}/books/{book_id}/audio-progress",
            json={
                "percentage": percentage,
                "currentFileId": current_file_id,
                "positionSeconds": position_seconds,
            },
        )

    async def get_playback_state(self, book_id: int) -> dict[str, Any] | None:
        """Return audiobook playback state, or ``None`` if absent."""
        try:
            data = await self.request("GET", f"{API_PREFIX}/audiobooks/{book_id}/playback-state")
        except ClientResponseError as err:
            if err.status == 404:
                return None
            raise
        return data or None

    async def get_continue_listening_book_ids(self, limit: int = 50) -> list[int]:
        """
        Return book ids from the continue-listening dashboard scroller.

        :param limit: Max books (BookOrbit clamps; server max is 50).
        """
        data = await self.request(
            "GET",
            f"{API_PREFIX}/dashboard/scrollers/continue-listening",
            params={"limit": max(1, int(limit))},
        )
        books = (data or {}).get("books") if isinstance(data, dict) else None
        if not isinstance(books, list):
            return []
        ids: list[int] = []
        for book in books:
            if not isinstance(book, dict) or book.get("id") is None:
                continue
            try:
                ids.append(int(book["id"]))
            except TypeError, ValueError:
                continue
        return ids

    async def put_playback_state(
        self,
        book_id: int,
        *,
        asset_id: str,
        position_ms: int,
        captured_at: str,
        operation_id: str,
        base_revision: int,
        manifest_revision: str,
    ) -> dict[str, Any]:
        """Create or update audiobook playback state."""
        return await self.request(  # type: ignore[no-any-return]
            "PUT",
            f"{API_PREFIX}/audiobooks/{book_id}/playback-state",
            json={
                "assetId": asset_id,
                "positionMs": position_ms,
                "capturedAt": captured_at,
                "operationId": operation_id,
                "baseRevision": base_revision,
                "manifestRevision": manifest_revision,
            },
        )

    async def get_cover(self, url: str) -> bytes | None:
        """Return cover image bytes for the given URL, or ``None`` if missing."""
        try:
            data = await self.request("GET", url)
        except ClientResponseError as err:
            if err.status == 404:
                return None
            raise
        return data if isinstance(data, bytes) and data else None

    async def get_audiobook_manifest(self, book_id: int) -> dict[str, Any]:
        """Return the audiobook playback manifest for a book."""
        return await self.request(  # type: ignore[no-any-return]
            "GET", f"{API_PREFIX}/audiobooks/{book_id}/manifest"
        )

    def stream_url(self, book_id: int, asset_id: str) -> str:
        """Return the absolute URL that serves one audiobook asset."""
        # Audio must use the audiobook content route; /books/files/{id}/serve rejects audio.
        return f"{self.base_url}{API_PREFIX}/audiobooks/{book_id}/assets/{asset_id}/content"

    async def open_file(
        self,
        book_id: int,
        asset_id: str,
        *,
        range_header: str | None = None,
        timeout: ClientTimeout | None = None,
    ) -> ClientResponse:
        """
        Open an audiobook asset for streaming.

        The caller must release the response. On HTTP 401 the token is refreshed once
        and the request is retried.

        :param book_id: Book identifier.
        :param asset_id: Manifest asset identifier.
        :param range_header: Optional HTTP Range header value.
        :param timeout: Optional request timeout override.
        :returns: Open aiohttp response.
        :raises LoginFailed: If authentication still fails after retry.
        """
        await self._ensure_token()
        extra = {"Range": range_header} if range_header else None
        for attempt in range(2):
            token = self.access_token
            kwargs: dict[str, Any] = {"headers": self._headers(extra), "ssl": self.verify_ssl}
            if timeout is not None:
                kwargs["timeout"] = timeout
            resp = await self.session.get(self.stream_url(book_id, asset_id), **kwargs)
            if resp.status != 401:
                return resp
            resp.release()
            if self.api_key:
                raise LoginFailed(
                    f"audiobook {book_id} asset {asset_id}: HTTP 401 (API key rejected)"
                )
            if attempt == 0:
                await self._reauthenticate(token)
        raise LoginFailed(f"audiobook {book_id} asset {asset_id}: HTTP 401 after re-authentication")

    async def _ensure_token(self) -> None:
        """Ensure an API key or access token is available before a request."""
        if self.api_key or self.access_token:
            return
        async with self._auth_lock:
            if not self.api_key and not self.access_token:
                await self._login()

    async def _reauthenticate(self, rejected_token: str | None) -> None:
        """Replace a rejected access token via refresh or login."""
        if self.api_key:
            raise LoginFailed("BookOrbit API key rejected")
        async with self._auth_lock:
            if self.access_token and self.access_token != rejected_token:
                return
            if not await self._refresh():
                await self._login()

    async def _verify_api_key(self) -> None:
        """Verify the configured API key against ``GET /api/v1/auth/me``."""
        async with self.session.get(
            self._url(f"{API_PREFIX}/auth/me"),
            headers=self._headers(),
            ssl=self.verify_ssl,
        ) as resp:
            # Only credential failures are permanent; 429/5xx must stay retryable.
            if resp.status in {401, 403}:
                raise LoginFailed(f"BookOrbit API key authentication failed: HTTP {resp.status}")
            if resp.status >= 400:
                raise ClientResponseError(
                    resp.request_info,
                    resp.history,
                    status=resp.status,
                    message=f"BookOrbit API key verification failed: HTTP {resp.status}",
                )
            data = await resp.json()
            if not isinstance(data, dict) or not data:
                raise LoginFailed("BookOrbit auth/me returned an invalid response")

    async def _login(self) -> None:
        """Perform username/password login and capture tokens."""
        async with self.session.post(
            self._url(f"{API_PREFIX}/auth/login"),
            json={"username": self.username, "password": self.password},
            ssl=self.verify_ssl,
        ) as resp:
            # Only credential failures are permanent; 429/5xx must stay retryable.
            if resp.status in {401, 403}:
                raise LoginFailed(f"BookOrbit login failed: HTTP {resp.status}")
            if resp.status >= 400:
                raise ClientResponseError(
                    resp.request_info,
                    resp.history,
                    status=resp.status,
                    message=f"BookOrbit login failed: HTTP {resp.status}",
                )
            data = await resp.json()
            token = data.get("accessToken") if isinstance(data, dict) else None
            if not token:
                raise LoginFailed("BookOrbit login response has no accessToken")
            self.access_token = token
            self._capture_refresh_cookie(resp)

    async def _refresh(self) -> bool:
        """
        Attempt token refresh; return whether a new access token was stored.

        Rejected refresh credentials (401/403) return False so callers can fall
        back to password login. Temporary upstream failures (429/5xx and other
        non-auth HTTP errors) raise ``ClientResponseError`` instead of triggering
        a login.
        """
        if not self.refresh_token:
            return False
        async with self.session.post(
            self._url(f"{API_PREFIX}/auth/refresh"),
            headers={"Cookie": f"{REFRESH_COOKIE}={self.refresh_token}"},
            ssl=self.verify_ssl,
        ) as resp:
            if resp.status in {401, 403}:
                return False
            if resp.status >= 400:
                raise ClientResponseError(
                    resp.request_info,
                    resp.history,
                    status=resp.status,
                    message=f"BookOrbit token refresh failed: HTTP {resp.status}",
                )
            data = await resp.json()
            token = data.get("accessToken") if isinstance(data, dict) else None
            if not token:
                return False
            self.access_token = token
            self._capture_refresh_cookie(resp)  # cookie may be rotated
            return True

    async def _search(self, endpoint: str, query: str) -> list[dict[str, Any]]:
        """Run a GET search endpoint and return item dicts."""
        payload = await self.request("GET", f"{API_PREFIX}/{endpoint}", params={"q": query})
        return self._extract_items(payload)

    def _url(self, path: str) -> str:
        """Build an absolute URL from a path or return an absolute URL unchanged."""
        if path.startswith(("http://", "https://")):
            return path
        return f"{self.base_url}{path}"

    def _capture_refresh_cookie(self, response: Any) -> None:
        """Store the refresh cookie from an auth response when present."""
        morsel = response.cookies.get(REFRESH_COOKIE)
        if morsel is not None and morsel.value:
            self.refresh_token = morsel.value

    def _headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        """Build request headers including the API key or bearer token when available."""
        headers: dict[str, str] = dict(extra or {})
        token = self.api_key or self.access_token
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def _send(self, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        """Send one HTTP request and return status plus body."""
        headers = self._headers(kwargs.pop("headers", None))
        async with self.session.request(
            method, self._url(path), headers=headers, ssl=self.verify_ssl, **kwargs
        ) as resp:
            status = resp.status
            if status in {401, 204}:
                return status, None
            if status >= 400:
                if (
                    status == 403
                    and self.api_key
                    and method.upper() not in {"GET", "HEAD", "OPTIONS"}
                    and await self._response_error_code(resp) == ERROR_CODE_API_KEY_READ_ONLY
                ):
                    raise BookOrbitReadOnlyKeyError(
                        f"{method} {path}: HTTP 403 ({ERROR_CODE_API_KEY_READ_ONLY})"
                    )
                raise ClientResponseError(
                    resp.request_info,
                    resp.history,
                    status=status,
                    message=f"{method} {path}: HTTP {status}",
                )
            if "json" in (resp.content_type or ""):
                return status, await resp.json()
            return status, await resp.read()

    async def _paginate_all(
        self,
        fetch_page: Callable[[int], Awaitable[Any]],
        *,
        what: str,
    ) -> list[dict[str, Any]]:
        """
        Fetch every page of a BookOrbit list endpoint.

        Raises :class:`BookOrbitIncompleteError` when the safety page bound is hit
        before the reported total (or a short final page) is reached, or when a
        page payload is not a supported list shape.
        """
        items: list[dict[str, Any]] = []
        seen_ids: set[Any] = set()
        reported_total: int | None = None
        for page in range(QUERY_MAX_PAGES):
            payload = await fetch_page(page)
            page_items = self._require_page_items(payload, what=what)
            for item in page_items:
                item_id = item.get("id") if isinstance(item, dict) else None
                if item_id is None:
                    continue
                if item_id in seen_ids:
                    # Overlapping pages (e.g. a title edit mid-scan) would otherwise
                    # inflate len(items) toward total while omitting later books.
                    raise BookOrbitIncompleteError(
                        f"BookOrbit {what} returned overlapping pages (duplicate id {item_id})."
                    )
                seen_ids.add(item_id)
            items.extend(page_items)
            if isinstance(payload, dict) and payload.get("total") is not None:
                reported_total = int(payload["total"])
            if not page_items:
                # Empty page ends pagination only when the reported total is met;
                # otherwise a truncated list would drive sync deletions.
                if reported_total is not None and len(items) < reported_total:
                    raise BookOrbitIncompleteError(
                        f"BookOrbit {what} incomplete: got {len(items)} of {reported_total} items."
                    )
                break
            if not isinstance(payload, dict):
                # Bare JSON arrays have no page size/total; a short/empty page ends above.
                break
            page_size = int(payload.get("size") or QUERY_PAGE_SIZE)
            if reported_total is not None:
                if len(items) >= reported_total:
                    break
            elif len(page_items) < page_size:
                break
        else:
            raise BookOrbitIncompleteError(
                f"BookOrbit {what} exceeded {QUERY_MAX_PAGES} pages ({len(items)} items collected)."
            )
        return items

    @staticmethod
    async def _response_error_code(resp: ClientResponse) -> str | None:
        """Return BookOrbit's JSON ``errorCode`` field from an error response, if present."""
        if "json" not in (resp.content_type or ""):
            return None
        try:
            payload = await resp.json()
        except ClientError, ValueError:
            return None
        if isinstance(payload, dict):
            error_code = payload.get("errorCode")
            if isinstance(error_code, str):
                return error_code
        return None

    @staticmethod
    def _build_query(page: int) -> dict[str, Any]:
        """Build a BookOrbit books query payload for one page."""
        return {
            "filter": {
                "type": "group",
                "join": "AND",
                "rules": [
                    {
                        "type": "rule",
                        "field": "format",
                        "operator": "includesAny",
                        "value": sorted(AUDIO_FORMATS),
                    }
                ],
            },
            "sort": [{"field": "title", "dir": "asc"}],
            "pagination": {"page": page, "size": QUERY_PAGE_SIZE},
        }

    @staticmethod
    def _require_page_items(payload: Any, *, what: str) -> list[dict[str, Any]]:
        """
        Return items from a supported page payload, or raise incomplete.

        Accepts a bare JSON array or an object with a list under a known key
        (including an empty list). Rejects ``{}``, HTML/bytes, and other shapes
        that would otherwise look like a successful empty catalog.
        """
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in _ITEM_KEYS:
                if isinstance(payload.get(key), list):
                    return payload[key]  # type: ignore[no-any-return]
            raise BookOrbitIncompleteError(f"BookOrbit {what} returned an unsupported page object.")
        raise BookOrbitIncompleteError(f"BookOrbit {what} returned an unsupported page payload.")

    @staticmethod
    def _extract_items(payload: Any) -> list[dict[str, Any]]:
        """Extract a list of item dicts from a list or paged payload."""
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in _ITEM_KEYS:
                if isinstance(payload.get(key), list):
                    return payload[key]  # type: ignore[no-any-return]
        return []
