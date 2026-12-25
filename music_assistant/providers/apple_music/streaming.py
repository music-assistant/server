"""Streaming and Widevine decryption for Apple Music."""

from __future__ import annotations

import base64
import json
import os
from typing import TYPE_CHECKING, Any, cast

import aiofiles
from aiohttp import ClientTimeout
from aiohttp.client_exceptions import ClientError
from music_assistant_models.enums import ContentType, StreamType
from music_assistant_models.errors import AudioError, MediaNotFoundError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails
from pywidevine import PSSH, Cdm, Device, DeviceTypes
from pywidevine.license_protocol_pb2 import WidevinePsshData
from shortuuid import uuid

from music_assistant.helpers.json import json_loads
from music_assistant.helpers.playlists import fetch_playlist

from .constants import (
    CACHE_CATEGORY_DECRYPT_KEY,
    DECRYPT_CLIENT_ID_FILENAME,
    DECRYPT_PRIVATE_KEY_FILENAME,
    WIDEVINE_BASE_PATH,
)
from .helpers.utils import is_library_id

if TYPE_CHECKING:
    from .provider import AppleMusicProvider

LICENSE_TIMEOUT = ClientTimeout(total=20)

# Apple refuses explicit songs with this failure type when the account only allows clean music
EXPLICIT_CONTENT_RESTRICTED = "3082"
EXPLICIT_CONTENT_RESTRICTED_HINT = (
    "Explicit songs are blocked for this Apple account. To allow them, open Settings on "
    "music.apple.com, turn Content Restrictions on and set Music to Explicit, "
    "also when the switch already reads Off."
)


class LicenseRefusedError(MediaNotFoundError):
    """Apple answered a license request without a license for this account."""

    def __init__(self, label: str, status: Any, error_code: Any) -> None:
        """
        Initialize the error.

        :param label: The item the license was for, for the message.
        :param status: The status in Apple's answer.
        :param error_code: The error code in Apple's answer.
        """
        super().__init__(f"No license found for {label} (status {status}, error {error_code})")
        self.status = status
        self.error_code = error_code


class AppleMusicStreamingManager:
    """Handles stream URL resolution and Widevine decryption."""

    def __init__(self, provider: AppleMusicProvider) -> None:
        """Initialize streaming manager."""
        self.provider = provider
        self.api = provider.api_client
        self.logger = provider.logger
        self._decrypt_client_id: bytes | None = None
        self._decrypt_private_key: bytes | None = None
        self._session_id: str | None = None

    async def initialize(self) -> None:
        """Load Widevine CDM files and create a session ID."""
        self._session_id = str(uuid())
        try:
            async with aiofiles.open(
                os.path.join(WIDEVINE_BASE_PATH, DECRYPT_CLIENT_ID_FILENAME), "rb"
            ) as _file:
                self._decrypt_client_id = await _file.read()
            async with aiofiles.open(
                os.path.join(WIDEVINE_BASE_PATH, DECRYPT_PRIVATE_KEY_FILENAME), "rb"
            ) as _file:
                self._decrypt_private_key = await _file.read()
        except FileNotFoundError:
            self.logger.warning(
                "Widevine CDM files not found at %s. "
                "Streaming of encrypted catalog tracks will not work. "
                "Radio stations and unencrypted library tracks are still available.",
                WIDEVINE_BASE_PATH,
            )

    async def get_stream_details(self, item_id: str) -> StreamDetails:
        """Return StreamDetails for a single catalog or library track."""
        stream_metadata = await self._fetch_song_stream_metadata(item_id)
        license_url = stream_metadata.get("hls-key-server-url")
        if is_library_id(item_id) and not license_url:
            # Uploads and iTunes Match are the only library items Apple serves in the
            # clear, and they are recognisable by the absence of a key server rather
            # than by the ID form. Everything else takes the Widevine path below.
            try:
                stream_url = stream_metadata["assets"][0]["URL"]
            except (KeyError, IndexError, TypeError) as exc:
                raise MediaNotFoundError(
                    f"Failed to extract stream URL for library track {item_id}: {exc}"
                ) from exc
            return StreamDetails(
                item_id=item_id,
                provider=self.provider.instance_id,
                path=stream_url,
                stream_type=StreamType.HTTP,
                audio_format=AudioFormat(content_type=ContentType.UNKNOWN),
                can_seek=True,
                allow_seek=True,
            )
        if not self._decrypt_client_id or not self._decrypt_private_key:
            raise MediaNotFoundError(
                "Widevine CDM files are not available. "
                "Cannot stream encrypted catalog tracks without them."
            )
        if not license_url:
            raise MediaNotFoundError(f"No key server offered for song {item_id}.")
        stream_url, uri = await self._parse_stream_url_and_uri(stream_metadata["assets"])
        if not stream_url or not uri:
            raise MediaNotFoundError("No stream URL found for song.")
        key_id = base64.b64decode(uri.split(",")[1])
        # A purchased library track is licensed under the adam ID of the purchase, not
        # under its library ID, which the license server rejects with status -1003.
        # webPlayback reports that adam ID as songId, and for a catalog track songId is
        # the catalog ID, so this is the same value the catalog path always sent.
        adam_id = stream_metadata.get("songId") or item_id
        return StreamDetails(
            item_id=item_id,
            provider=self.provider.instance_id,
            audio_format=AudioFormat(content_type=ContentType.MP4, codec_type=ContentType.AAC),
            stream_type=StreamType.ENCRYPTED_HTTP,
            decryption_key=await self._get_decryption_key(
                license_url, key_id, uri, item_id, adam_id
            ),
            path=stream_url,
            # skips ffmpeg's scan of every fragment over HTTPS before the first output
            extra_input_args=["-fflags", "+ignidx"],
            can_seek=True,
            allow_seek=True,
        )

    @property
    def cdm_available(self) -> bool:
        """Return if the Widevine device files of this provider were loaded."""
        return bool(self._decrypt_client_id and self._decrypt_private_key)

    async def get_content_key(
        self,
        license_url: str,
        pssh: PSSH,
        request: dict[str, Any],
        label: str,
        headers: dict[str, str] | None = None,
        ssl: bool = True,
        check_status: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """
        Return the content key from a Widevine license of this account, with Apple's answer.

        :param license_url: The license server to ask.
        :param pssh: The Widevine PSSH of the content.
        :param request: The fields the license server needs next to the challenge.
        :param label: The item the license is for, for the error messages.
        :param headers: Headers to send next to the decryption headers.
        :param ssl: Whether the certificate of the license server is checked.
        :param check_status: Treat a non-zero status in the answer as a refusal, even when
            the answer also holds a license.
        :raises LicenseRefusedError: If the answer holds no license or is refused.
        :raises MediaNotFoundError: If the answer is not readable or holds no content key.
        :raises ClientResponseError: If the license server answers with an HTTP error.
        """
        device = Device(
            client_id=self._decrypt_client_id,
            private_key=self._decrypt_private_key,
            type_=DeviceTypes.ANDROID,
            security_level=3,
            flags={},
        )
        cdm = Cdm.from_device(device)
        session_id = cdm.open()
        try:
            challenge = cdm.get_license_challenge(session_id, pssh)
            body = {
                "challenge": base64.b64encode(challenge).decode("utf-8"),
                "key-system": "com.widevine.alpha",
                **request,
            }
            async with (
                self.api.throttler.acquire(),
                self.provider.mass.http_session.post(
                    license_url,
                    data=json.dumps(body),
                    headers={**self._decryption_headers, **(headers or {})},
                    ssl=ssl,
                    timeout=LICENSE_TIMEOUT,
                ) as response,
            ):
                response.raise_for_status()
                answer = await response.json(loads=json_loads, content_type=None)
            if not isinstance(answer, dict):
                raise MediaNotFoundError(f"Unable to read the license answer for {label}.")
            status = answer.get("status")
            if not answer.get("license") or (check_status and status not in (0, None)):
                raise LicenseRefusedError(label, status, answer.get("errorCode"))
            cdm.parse_license(session_id, answer["license"])
            key = next((key for key in cdm.get_keys(session_id) if key.type == "CONTENT"), None)
            if not key:
                raise MediaNotFoundError(f"Unable to get decryption key for {label}.")
            return key.key.hex(), answer
        finally:
            cdm.close(session_id)

    async def _fetch_song_stream_metadata(self, song_id: str) -> dict[str, Any]:
        """Get the stream metadata for a song from Apple Music."""
        playback_url = "https://play.music.apple.com/WebObjects/MZPlay.woa/wa/webPlayback"
        data: dict[str, Any] = {}
        self.logger.debug("_fetch_song_stream_metadata: Check if Library ID: %s", song_id)
        if is_library_id(song_id):
            data["universalLibraryId"] = song_id
            data["isLibrary"] = True
        else:
            data["salableAdamId"] = song_id
        for retry in (True, False):
            try:
                async with self.provider.mass.http_session.post(
                    playback_url,
                    headers=self._decryption_headers,
                    json=data,
                    ssl=True,
                ) as response:
                    response.raise_for_status()
                    content = await response.json(loads=json_loads)
                    _raise_on_refusal(song_id, content)
                    return cast("dict[str, Any]", content["songList"][0])
            except (MediaNotFoundError, ClientError) as exc:
                if retry:
                    self.logger.warning("Failed to get song stream metadata: %s", exc)
                    continue
                raise
        raise MediaNotFoundError(f"Failed to get song stream metadata for {song_id}")

    async def _parse_stream_url_and_uri(
        self, stream_assets: list[dict[str, Any]]
    ) -> tuple[str | None, str | None]:
        """Parse the stream URL and key URI from the song assets."""
        ctrp256_urls = [asset["URL"] for asset in stream_assets if asset["flavor"] == "28:ctrp256"]
        if not ctrp256_urls:
            raise MediaNotFoundError("No ctrp256 URL found for song.")
        playlist_url = ctrp256_urls[0]
        playlist_items = await fetch_playlist(
            self.provider.mass, ctrp256_urls[0], raise_on_hls=False
        )
        playlist_item = playlist_items[0]
        base_path = playlist_url.rsplit("/", 1)[0]
        track_url = base_path + "/" + playlist_items[0].path
        key = playlist_item.key
        return (track_url, key)

    @property
    def _decryption_headers(self) -> dict[str, str]:
        """Return headers required for decryption requests."""
        return {
            "authorization": f"Bearer {self.provider.music_app_token}",
            "media-user-token": cast("str", self.provider.music_user_token),
            "connection": "keep-alive",
            "accept": "application/json",
            "origin": "https://music.apple.com",
            "referer": "https://music.apple.com/",
            "accept-encoding": "gzip, deflate, br",
            "content-type": "application/json;charset=utf-8",
            # mimics the Apple Music web player these requests come from (#1315)
            "user-agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                " (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36"
            ),
        }

    async def _get_decryption_key(
        self, license_url: str, key_id: bytes, uri: str, item_id: str, adam_id: str
    ) -> str:
        """
        Get (or retrieve from cache) the decryption key for a song.

        :param item_id: The provider item ID, which tells the license server whether this is a
            library song, and is used for caching and error messages.
        :param adam_id: The adam ID the license is requested under, which differs from
            ``item_id`` for a purchased library track.
        """
        if decryption_key := await self.provider.mass.cache.get(
            key=item_id,
            provider=self.provider.instance_id,
            category=CACHE_CATEGORY_DECRYPT_KEY,
            checksum=self._session_id,
        ):
            self.logger.debug("Decryption key for %s found in cache.", item_id)
            return cast("str", decryption_key)
        decryption_key, _ = await self.get_content_key(
            license_url,
            self._build_pssh(key_id),
            {
                "uri": uri,
                "adamId": adam_id,
                # without it Apple refuses a library song whose catalog version was replaced
                "isLibrary": is_library_id(item_id),
                "user-initiated": True,
            },
            f"song {item_id}",
            ssl=False,
        )
        self.provider.mass.create_task(
            self.provider.mass.cache.set(
                key=item_id,
                data=decryption_key,
                expiration=3600,
                provider=self.provider.instance_id,
                category=CACHE_CATEGORY_DECRYPT_KEY,
                checksum=self._session_id,
            )
        )
        return decryption_key

    def _build_pssh(self, key_id: bytes) -> PSSH:
        """Build a Widevine PSSH object for the given key ID."""
        pssh_data = WidevinePsshData()
        pssh_data.algorithm = WidevinePsshData.AESCTR
        pssh_data.key_ids.append(key_id)
        init_data = base64.b64encode(pssh_data.SerializeToString()).decode("utf-8")
        return PSSH.new(system_id=PSSH.SystemId.Widevine, init_data=init_data)


def _raise_on_refusal(song_id: str, answer: dict[str, Any]) -> None:
    """Raise when Apple's webPlayback answer refuses the song."""
    if not (failure_type := answer.get("failureType")):
        return
    message = answer.get("customerMessage") or answer.get("failureMessage")
    refusal = (
        f"Apple Music refused song {song_id} "
        f"(failure type {failure_type}): {message or 'no reason given'}"
    )
    if str(failure_type) == EXPLICIT_CONTENT_RESTRICTED:
        # the song exists, so it stays available and this message reaches the user
        raise AudioError(f"{refusal} {EXPLICIT_CONTENT_RESTRICTED_HINT}")
    raise MediaNotFoundError(refusal)
