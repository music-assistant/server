"""
Small async client for the (unofficial) Tonie Cloud API.

Covers just what uploading to a Creative Tonie needs: login, listing the Creative Tonies,
uploading an audio file and setting the chapters of a Creative Tonie. Endpoints follow the
community library https://github.com/Wilhelmsson177/tonie-api, which uses blocking requests
and therefore does not fit into Music Assistant.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from aiohttp import ClientResponseError, ClientTimeout, FormData

if TYPE_CHECKING:
    from pathlib import Path

    from aiohttp import ClientSession

API_URL = "https://api.tonie.cloud/v2"
TOKEN_URL = "https://login.tonies.com/auth/realms/tonies/protocol/openid-connect/token"  # noqa: S105
CLIENT_ID = "my-tonies"
_TIMEOUT = ClientTimeout(total=30)
# an upload of a long track may take a while on a slow uplink
_UPLOAD_TIMEOUT = ClientTimeout(total=30 * 60)


class TonieAuthError(Exception):
    """Login to the Tonie Cloud failed (wrong credentials)."""


class TonieCloudError(Exception):
    """The Tonie Cloud answered with an error."""


@dataclass
class Chapter:
    """A chapter of a Creative Tonie."""

    id: str
    title: str
    file: str
    seconds: float = 0
    transcoding: bool = False
    # the chapter as the API sent it, to send it back unchanged in a PATCH
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Chapter:
        """Create from an API dict."""
        return cls(
            id=raw.get("id", ""),
            title=raw.get("title", ""),
            file=raw.get("file", ""),
            seconds=float(raw.get("seconds") or 0),
            transcoding=bool(raw.get("transcoding")),
            raw=dict(raw),
        )


@dataclass
class CreativeTonie:
    """A Creative Tonie of a household."""

    id: str
    household_id: str
    name: str
    image_url: str | None
    seconds_remaining: float
    seconds_present: float
    chapters_remaining: int
    chapters_present: int
    transcoding: bool
    chapters: list[Chapter] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CreativeTonie:
        """Create from an API dict."""
        return cls(
            id=raw["id"],
            household_id=raw["householdId"],
            name=raw.get("name", ""),
            image_url=raw.get("imageUrl"),
            seconds_remaining=float(raw.get("secondsRemaining") or 0),
            seconds_present=float(raw.get("secondsPresent") or 0),
            chapters_remaining=int(raw.get("chaptersRemaining") or 0),
            chapters_present=int(raw.get("chaptersPresent") or 0),
            transcoding=bool(raw.get("transcoding")),
            chapters=[Chapter.from_dict(x) for x in raw.get("chapters") or []],
        )

    @property
    def key(self) -> str:
        """Return a single string that identifies this tonie (household and tonie id)."""
        return f"{self.household_id}/{self.id}"


class TonieCloud:
    """Async client for the Tonie Cloud."""

    def __init__(self, http_session: ClientSession, username: str, password: str) -> None:
        """Initialize the client; nothing is requested until the first call."""
        self._http = http_session
        self._username = username
        self._password = password
        self._token: str | None = None
        self._token_expires = 0.0

    async def login(self) -> None:
        """Request a new access token; raises TonieAuthError on wrong credentials."""
        data = {
            "grant_type": "password",
            "client_id": CLIENT_ID,
            "scope": "openid",
            "username": self._username,
            "password": self._password,
        }
        async with self._http.post(TOKEN_URL, data=data, timeout=_TIMEOUT) as resp:
            if resp.status in (400, 401):
                msg = "Login to the Tonie Cloud failed, check e-mail address and password"
                raise TonieAuthError(msg)
            if resp.status >= 400:
                msg = f"Tonie login answered with HTTP {resp.status}"
                raise TonieCloudError(msg)
            body = await resp.json()
        self._token = body["access_token"]
        # renew a little before the token runs out
        self._token_expires = time.monotonic() + int(body.get("expires_in", 300)) - 30

    async def get_config(self) -> dict[str, Any]:
        """Return the backend config (maxChapters, maxSeconds, maxBytes, accepts, ...)."""
        config: dict[str, Any] = await self._request("GET", "config")
        return config

    async def get_creative_tonies(self) -> list[CreativeTonie]:
        """Return the Creative Tonies of all households of the account."""
        tonies: list[CreativeTonie] = []
        try:
            for household in await self._request("GET", "households"):
                raw = await self._request("GET", f"households/{household['id']}/creativetonies")
                tonies.extend(CreativeTonie.from_dict(x) for x in raw)
        except (KeyError, TypeError, ValueError) as err:
            msg = f"Unexpected answer of the Tonie Cloud: {err!r}"
            raise TonieCloudError(msg) from err
        return tonies

    async def get_creative_tonie(self, key: str) -> CreativeTonie:
        """Return a single Creative Tonie by its key (household_id/tonie_id)."""
        household_id, tonie_id = key.split("/", 1)
        raw = await self._request("GET", f"households/{household_id}/creativetonies/{tonie_id}")
        try:
            return CreativeTonie.from_dict(raw)
        except (KeyError, TypeError, ValueError) as err:
            msg = f"Unexpected answer of the Tonie Cloud: {err!r}"
            raise TonieCloudError(msg) from err

    async def upload_file(self, path: Path, content_type: str) -> str:
        """Upload an audio file to the Tonie Cloud storage and return its file id."""
        upload = await self._request("POST", "file")
        request = upload["request"]
        form = FormData()
        for name, value in request["fields"].items():
            form.add_field(name, value)
        file = await asyncio.to_thread(path.open, "rb")
        try:
            # S3 wants the file as the last field of the form
            form.add_field(
                "file",
                file,
                filename=request["fields"].get("key", path.name),
                content_type=content_type,
            )
            async with self._http.post(request["url"], data=form, timeout=_UPLOAD_TIMEOUT) as resp:
                try:
                    resp.raise_for_status()
                except ClientResponseError as err:
                    text = await resp.text()
                    msg = f"Upload to the Tonie Cloud storage failed: {err.status} {text[:300]}"
                    raise TonieCloudError(msg) from err
        finally:
            await asyncio.to_thread(file.close)
        return str(upload["fileId"])

    async def add_chapter(self, tonie: CreativeTonie, file_id: str, title: str) -> None:
        """Append an uploaded file as a new chapter to a Creative Tonie."""
        await self._request(
            "POST",
            f"households/{tonie.household_id}/creativetonies/{tonie.id}/chapters",
            json={"title": title, "file": file_id},
        )

    async def set_chapters(self, tonie: CreativeTonie, chapters: list[dict[str, Any]]) -> None:
        """
        Replace the chapter list of a Creative Tonie.

        Takes existing chapters (as the API sent them, title changed if wanted) in the wanted
        order; a chapter left out is deleted.
        """
        await self._request(
            "PATCH",
            f"households/{tonie.household_id}/creativetonies/{tonie.id}",
            json={"chapters": chapters},
        )

    async def _request(self, method: str, path: str, json: Any = None) -> Any:
        """Send an authorized request to the API, logging in (again) when needed."""
        for attempt in range(2):
            if self._token is None or time.monotonic() >= self._token_expires:
                await self.login()
            headers = {"Authorization": f"Bearer {self._token}"}
            async with self._http.request(
                method, f"{API_URL}/{path}", json=json, headers=headers, timeout=_TIMEOUT
            ) as resp:
                if resp.status == 401:
                    if attempt == 0:
                        self._token = None
                        continue
                    msg = f"{method} {path}: not authorized"
                    raise TonieAuthError(msg)
                if resp.status >= 400:
                    text = await resp.text()
                    msg = f"{method} {path} answered with HTTP {resp.status}: {text[:300]}"
                    raise TonieCloudError(msg)
                if resp.status == 204:
                    return None
                try:
                    return await resp.json(content_type=None)
                except ValueError as err:
                    # a maintenance page instead of the API, for example
                    msg = f"{method} {path} answered no JSON"
                    raise TonieCloudError(msg) from err
        msg = f"{method} {path}: not authorized"
        raise TonieAuthError(msg)
