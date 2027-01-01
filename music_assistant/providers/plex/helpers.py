"""Several helpers/utils for the Plex Music Provider."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import platform
import re
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import plexapi
import requests
from music_assistant_models.enums import ImageType, MediaType, ProviderFeature
from music_assistant_models.media_items import MediaItemImage, UniqueList
from plexapi.exceptions import PlexApiException
from plexapi.gdm import GDM
from plexapi.library import LibrarySection as PlexLibrarySection
from plexapi.library import MusicSection as PlexMusicSection
from plexapi.myplex import MyPlexAccount
from plexapi.server import PlexServer

from music_assistant.constants import APPLICATION_NAME
from music_assistant.helpers.rating import stars_from_scale
from music_assistant.providers.plex.constants import (
    AUTH_TOKEN_UNAUTH,
    ERR_SERVER_UNREACHABLE,
    SERVER_CONNECT_TIMEOUT,
    SERVER_PREFERRED_CONNECTION_GRACE,
)

if TYPE_CHECKING:
    from plexapi.base import PlexObject
    from plexapi.myplex import MyPlexResource

    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(__name__)

# Matches the leading timestamp of an LRC lyric line, e.g. "[01:23.45]".
_LRC_TIMESTAMP_RE = re.compile(r"^\s*\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]", re.MULTILINE)

# Plex rates on a scale of 0 to 10, where 10 is five stars.
HIGHEST_USER_RATING = 10

# Library type constants
CONF_LIBRARY_TYPE = "library_type"
LIBRARY_TYPE_MUSIC = "music"
LIBRARY_TYPE_AUDIOBOOKS = "audiobooks"
LIBRARY_TYPE_PODCASTS = "podcasts"

# Feature sets per library type
SUPPORTED_FEATURES: set[ProviderFeature] = {
    ProviderFeature.LIBRARY_ARTISTS,
    ProviderFeature.LIBRARY_ALBUMS,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.PLAYLIST_TRACKS_EDIT,
    ProviderFeature.PLAYLIST_TRACKS_MOVE,
    ProviderFeature.FAVORITE_ALBUMS_EDIT,
    ProviderFeature.FAVORITE_TRACKS_EDIT,
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.SIMILAR_TRACKS,
    ProviderFeature.RECOMMENDATIONS,
}

AUDIOBOOK_FEATURES: set[ProviderFeature] = {
    ProviderFeature.LIBRARY_AUDIOBOOKS,
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.RECOMMENDATIONS,
}

PODCAST_FEATURES: set[ProviderFeature] = {
    ProviderFeature.LIBRARY_PODCASTS,
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.RECOMMENDATIONS,
}

# Mapping of library type to the media types it supports
LIBRARY_TYPE_TO_MEDIA_TYPES: dict[str, tuple[MediaType, ...]] = {
    LIBRARY_TYPE_MUSIC: (MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK, MediaType.PLAYLIST),
    LIBRARY_TYPE_AUDIOBOOKS: (MediaType.AUDIOBOOK,),
    LIBRARY_TYPE_PODCASTS: (MediaType.PODCAST, MediaType.PODCAST_EPISODE),
}


@dataclass(frozen=True)
class PlexSectionInfo:
    """Metadata about a Plex library section for config auto-detection."""

    display_name: str
    section_title: str
    server_name: str
    section_type: str
    is_tracking_progress: bool


@dataclass(frozen=True)
class PlexAccountServer:
    """A Plex server the signed-in account can reach, as plex.tv lists it."""

    server_id: str
    name: str
    owned: bool


def _library_tracks_progress(section: PlexLibrarySection) -> bool:
    """
    Check if a music section stores per-track progress (resumable content).

    Uses the ``enableTrackOffsets`` library preference ("Store track progress"
    advanced setting). When enabled, Plex treats tracks as resumable content,
    which is characteristic of long-form audio libraries such as audiobooks and podcasts.
    """
    try:
        settings = section.settings()
        section_title = getattr(section, "title", "<unknown>")
        LOGGER.debug(
            "Library '%s' settings: %r",
            section_title,
            [{"id": s.id, "value": s.value, "type": getattr(s, "type", "?")} for s in settings],
        )
        for setting in settings:
            if setting.id == "enableTrackOffsets":
                # Plex may return the value as a bool or string.
                val = setting.value
                is_enabled = val is True or (isinstance(val, str) and val.lower() in ("true", "1"))
                if is_enabled:
                    LOGGER.debug(
                        "Library '%s' flagged as resumable (enableTrackOffsets=%s)",
                        section_title,
                        val,
                    )
                    return True
        LOGGER.debug(
            "Library '%s' not flagged as resumable (enableTrackOffsets absent or disabled)",
            section_title,
        )
    except (PlexApiException, requests.exceptions.RequestException) as err:
        LOGGER.warning(
            "Failed to read library settings for '%s': %s",
            getattr(section, "title", "<unknown>"),
            err,
        )
    return False


def configure_plex_identity(client_id: str) -> None:
    """
    Configure plexapi to identify as Music Assistant with the given client identifier.

    :param client_id: Stable client identifier to advertise (Music Assistant's server id).
    """
    # plexapi defaults the client identifier to the MAC address, which is unstable in
    # containers. Plex binds OAuth tokens to it, so it must stay stable across restarts.
    plexapi.X_PLEX_PRODUCT = APPLICATION_NAME
    plexapi.X_PLEX_DEVICE_NAME = APPLICATION_NAME
    plexapi.X_PLEX_IDENTIFIER = client_id
    plexapi.BASE_HEADERS["X-Plex-Product"] = APPLICATION_NAME
    plexapi.BASE_HEADERS["X-Plex-Device-Name"] = APPLICATION_NAME
    plexapi.BASE_HEADERS["X-Plex-Client-Identifier"] = client_id


def disable_plexapi_auto_reload() -> None:
    """
    Make plexapi return a missing attribute as is, instead of requesting the item again.

    Applies to every Plex object created afterwards. An explicit reload() still works.
    """
    # plexapi sends that request from a plain attribute read, so it would block the event loop
    plexapi.CONFIG.data.setdefault("plexapi", {})["autoreload"] = "false"


def compute_client_id(plex_provider_id: str, ma_player_id: str) -> str:
    """
    Return the stable Plex client identifier of a Music Assistant player.

    The Plex provider reports a player's playback under this identifier, and Plex Connect
    uses it as GDM Resource-Identifier, companion server machineIdentifier and plex.tv
    X-Plex-Client-Identifier, so Plex sees the player as one and the same device.

    :param plex_provider_id: Instance id of the Plex music provider.
    :param ma_player_id: The Music Assistant player id.
    """
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_DNS,
            f"music-assistant-plex-{plex_provider_id}-{ma_player_id}",
        )
    )


def player_client_headers(client_id: str, device_name: str) -> dict[str, str]:
    """
    Return the headers that present a Music Assistant player to the Plex server.

    :param client_id: The player's client identifier, see compute_client_id.
    :param device_name: The name Plex shows for the player.
    """
    return {
        # header values are sent as Latin-1, so the UTF-8 bytes of the name are passed
        # as Latin-1 text to reach Plex as UTF-8 in any script
        "X-Plex-Device-Name": device_name.encode().decode("latin-1"),
        "X-Plex-Session-Identifier": client_id,
        "X-Plex-Client-Identifier": client_id,
        "X-Plex-Product": APPLICATION_NAME,
        "X-Plex-Platform": APPLICATION_NAME,
        "X-Plex-Platform-Version": platform.release(),
    }


def extract_library_name(conf_value: str) -> str:
    """
    Extract the library name from a config value that may include server name.

    Config values from get_config_entries include the server prefix:
    '<server name> / <library name>'. When typed manually by the user,
    the value may just be '<library name>'.

    :param conf_value: The raw config value for a library setting.
    :return: The library name (without server prefix if present).
    """
    if " / " in conf_value:
        return conf_value.split(" / ", 1)[1].strip()
    return conf_value.strip()


class PlexServerAccessError(Exception):
    """The signed-in Plex account has no verified access token for the Plex server."""


def resolve_server_auth_token(
    auth_token: str,
    plex_url: str,
    session: requests.Session,
    myplex_account: MyPlexAccount | None = None,
) -> str:
    """
    Return the token to authenticate directly against this specific Plex server.

    The account-level MyPlex token only authenticates against servers this account owns.
    A server shared with the account (e.g. through a Plex Home managed/shared user) needs
    that resource's own access token instead - see
    https://github.com/music-assistant/support/issues/4892.

    The server is matched to the account's resources by the machine identifier it reports
    itself, so it doesn't matter which address it was configured with. A shared server is
    never reached with the account token: the server rejects it (401) or, for a request
    from a network allowed without authentication, treats it as the server owner - so the
    connection would silently run as another Plex user. Without a verified token this fails.

    Blocking IO: run in an executor thread.

    :param auth_token: The account-level MyPlex token.
    :param plex_url: Base URL of the Plex server, e.g. http://192.168.1.77:32400.
    :param session: The requests session used to reach the server.
    :param myplex_account: An already-authenticated MyPlexAccount to reuse, if available.
    :raises PlexServerAccessError: No verified token for this server exists for the account.
    :raises requests.RequestException: The server could not be reached.
    """
    machine_id = _get_machine_id(plex_url, session)
    resource, server_token = _find_account_server(auth_token, machine_id, myplex_account)
    if not resource.owned:
        LOGGER.debug(
            "Plex server %s is shared with this account (not owned) - "
            "using its own access token instead of the account token",
            plex_url,
        )
    return server_token


def list_account_servers(
    auth_token: str, myplex_account: MyPlexAccount | None = None
) -> list[PlexAccountServer]:
    """
    Return the Plex servers plex.tv lists for the account, owned ones first.

    Blocking IO: run in an executor thread.

    :param auth_token: The account-level MyPlex token.
    :param myplex_account: An already-authenticated MyPlexAccount to reuse, if available.
    :raises PlexServerAccessError: plex.tv did not list the account's servers.
    """
    servers = [
        PlexAccountServer(
            server_id=str(resource.clientIdentifier),
            name=str(resource.name),
            owned=bool(resource.owned),
        )
        for resource in _account_server_resources(auth_token, myplex_account)
    ]
    return sorted(servers, key=lambda server: (not server.owned, server.name.casefold()))


def connect_account_server(
    auth_token: str,
    server_id: str,
    myplex_account: MyPlexAccount | None = None,
    logger: logging.Logger = LOGGER,
) -> PlexServer:
    """
    Connect to a server of the account through the connections plex.tv lists for it.

    A local connection is preferred over a remote one, and that one over Plex Relay. A server
    shared with the account is never reached locally, and a remote or relay connection is only
    used over HTTPS.

    Blocking IO: run in an executor thread.

    :param auth_token: The account-level MyPlex token.
    :param server_id: The server's machine identifier.
    :param myplex_account: An already-authenticated MyPlexAccount to reuse, if available.
    :param logger: The logger for which connection answered, e.g. the provider's.
    :raises PlexServerAccessError: The account has no access to this server.
    :raises requests.ConnectionError: None of the server's connections answered.
    """
    resource, server_token = _find_account_server(auth_token, server_id, myplex_account)
    urls = _connection_urls(resource)
    session = requests.Session()
    # plexapi's own resource.connect() waits for every address to answer or time out, and
    # does not check which server answered
    executor = ThreadPoolExecutor(max_workers=max(1, len(urls)), thread_name_prefix="plex_connect")
    attempts = [
        executor.submit(_connect_verified, url, server_id, server_token, session) for url in urls
    ]
    # attempts that are still running at the end stop on their own timeout
    executor.shutdown(wait=False)
    for attempt in as_completed(attempts):
        if (err := attempt.exception()) is None:
            # addresses preferred over the first one that answered get a little longer
            wait(attempts[: attempts.index(attempt)], timeout=SERVER_PREFERRED_CONNECTION_GRACE)
            break
        logger.debug("Cannot use Plex connection %s: %s", urls[attempts.index(attempt)], err)
    else:
        raise requests.exceptions.ConnectionError(ERR_SERVER_UNREACHABLE)
    plex_server = next(a.result() for a in attempts if a.done() and a.exception() is None)
    is_relay = any(
        c.relay and plex_server._baseurl in (c.uri, c.httpuri) for c in resource.connections
    )
    logger.debug(
        "Connected to Plex server %s through %s",
        resource.name,
        "Plex Relay" if is_relay else "a direct connection",
    )
    return plex_server


async def get_account_server_section_info(auth_token: str, server_id: str) -> list[PlexSectionInfo]:
    """
    Get metadata for all music library sections on a server of the Plex account.

    :param auth_token: The account-level MyPlex token.
    :param server_id: The server's machine identifier.
    :raises PlexServerAccessError: The account has no access to this server.
    :raises requests.ConnectionError: None of the server's connections answered.
    """

    def _get_section_info() -> list[PlexSectionInfo]:
        return _music_sections(connect_account_server(auth_token, server_id))

    return await asyncio.to_thread(_get_section_info)


async def get_section_info(
    mass: MusicAssistant,
    auth_token: str | None,
    local_server_ssl: bool,
    local_server_ip: str,
    local_server_port: str,
    local_server_verify_cert: bool,
    instance_id: str | None = None,
) -> list[PlexSectionInfo]:
    """
    Get metadata for all music library sections on the Plex server.

    Returns PlexSectionInfo objects including auto-detection hints for resumable content.

    :param mass: MusicAssistant instance.
    :param auth_token: Authentication token for Plex server.
    :param local_server_ssl: Whether to use SSL/HTTPS.
    :param local_server_ip: IP address of the Plex server.
    :param local_server_port: Port of the Plex server.
    :param local_server_verify_cert: Whether to verify SSL certificate.
    :param instance_id: Provider instance ID to use for cache isolation.
    :raises PlexServerAccessError: The signed-in account has no verified access to the server.
    :raises requests.ConnectionError: The server could not be reached.
    """
    cache_key = "plex_section_info"
    cache_provider = instance_id or local_server_ip
    session = requests.Session()
    session.verify = local_server_verify_cert
    local_server_protocol = "https" if local_server_ssl else "http"
    plex_url = f"{local_server_protocol}://{local_server_ip}:{local_server_port}"
    server_token = auth_token
    if auth_token and auth_token != AUTH_TOKEN_UNAUTH:
        # verify the account's access to this server before trusting a cached result: the
        # cache is keyed on the verified server token, so it's only reused while it holds
        try:
            server_token = await asyncio.to_thread(
                resolve_server_auth_token, auth_token, plex_url, session
            )
        except requests.exceptions.ConnectionError as err:
            LOGGER.warning(
                "Could not connect to Plex server at %s:%s: %s",
                local_server_ip,
                local_server_port,
                err,
            )
            raise

    def _get_section_info() -> list[PlexSectionInfo]:
        plex_server: PlexServer
        try:
            if not server_token or server_token == AUTH_TOKEN_UNAUTH:
                # local (unauthenticated) connection, not via plex.tv
                plex_server = PlexServer(plex_url, session=session)
            else:
                plex_server = PlexServer(plex_url, server_token, session=session)
        except requests.exceptions.ConnectionError as err:
            LOGGER.warning(
                "Could not connect to Plex server at %s:%s: %s",
                local_server_ip,
                local_server_port,
                err,
            )
            raise
        return _music_sections(plex_server)

    if cache := await mass.cache.get(cache_key, checksum=server_token, provider=cache_provider):
        if isinstance(cache, list) and cache and all(isinstance(item, dict) for item in cache):
            try:
                return [PlexSectionInfo(**item) for item in cache]
            except TypeError:
                LOGGER.debug("Discarding corrupt plex_section_info cache entry", exc_info=True)
        else:
            LOGGER.debug("Discarding corrupt plex_section_info cache entry: %r", type(cache))

    result = await asyncio.to_thread(_get_section_info)
    await mass.cache.set(
        cache_key,
        [dataclasses.asdict(section) for section in result],
        checksum=server_token,
        expiration=3600,
        provider=cache_provider,
    )
    return result


async def discover_local_servers() -> tuple[str, int] | tuple[None, None]:
    """Discover all local plex servers on the network."""

    def _discover_local_servers() -> tuple[str, int] | tuple[None, None]:
        gdm = GDM()
        gdm.scan()
        if len(gdm.entries) > 0:
            entry = gdm.entries[0]
            data = entry.get("data")
            local_server_ip = entry.get("from")[0]
            local_server_port = data.get("Port")
            return local_server_ip, local_server_port
        return None, None

    return await asyncio.to_thread(_discover_local_servers)


def get_thumbnail_images(
    plex_media: PlexObject,
    provider_instance_id: str,
    attrs: tuple[str, ...] = ("thumb", "parentThumb", "grandparentThumb"),
) -> UniqueList[MediaItemImage] | None:
    """
    Get the thumbnail of a Plex object as MA image list, if available.

    :param plex_media: The Plex object to extract the thumbnail from.
    :param provider_instance_id: The provider instance id to set on the image.
    :param attrs: Plex attributes to check (in order) for a thumbnail.
    """
    if thumb := plex_media.firstAttr(*attrs):
        return UniqueList(
            [
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=thumb,
                    provider=provider_instance_id,
                    remotely_accessible=False,
                )
            ]
        )
    return None


def get_favorite_from_rating(
    plex_media: PlexObject, threshold: float, unlike_rating: float
) -> bool | None:
    """
    Derive the favorite state from the user rating of a Plex object.

    Returns None if the object has no user rating, or one that is neither a like nor a dislike.

    :param plex_media: The Plex object to read the user rating from.
    :param threshold: Minimum rating (0.0-10.0) to consider the item a like.
    :param unlike_rating: Maximum rating (0.0-10.0) to consider the item a dislike.
    """
    rating = getattr(plex_media, "userRating", None)
    if rating is None:
        return None
    if float(rating) >= threshold:
        return True
    if float(rating) <= unlike_rating:
        return False
    return None


def get_rating(plex_media: PlexObject) -> float | None:
    """
    Return the stars the user gave a Plex object, or None when it is not rated.

    :param plex_media: The Plex object to read the user rating from.
    """
    rating = getattr(plex_media, "userRating", None)
    return stars_from_scale(None if rating is None else float(rating), HIGHEST_USER_RATING)


def get_explicit(plex_media: PlexObject) -> bool | None:
    """
    Derive explicit status from a Plex object's content rating.

    Returns True or False based on the content rating, or None when it is unset.

    :param plex_media: The Plex object to read the content rating from.
    """
    # contentRating is not typed by plexapi on audio items, so read it from the raw payload.
    content_rating = plex_media._data.attrib.get("contentRating")
    if not content_rating or not isinstance(content_rating, str):
        return None
    return content_rating.lower() == "explicit"


def get_musicbrainz_id(plex_media: PlexObject) -> str | None:
    """
    Get the MusicBrainz identifier from a Plex object's guids, if available.

    :param plex_media: The Plex object (artist, album or track) to read from.
    """
    # Read guids from the cached payload so partial listing objects don't trigger a reload.
    for guid in plex_media._data.findall("Guid"):
        guid_id = str(guid.attrib.get("id") or "")
        if guid_id.startswith("mbid://"):
            return guid_id.removeprefix("mbid://")
    return None


def parse_plex_lyrics_payload(content: str) -> tuple[str, bool] | None:
    """
    Parse a Plex lyric stream payload into ``(lyrics, is_synced)``.

    Returns the lyrics as an LRC string when synced, plain text when not, or
    None when no usable lyrics are found.

    :param content: The raw lyric stream body returned by Plex.
    """
    if not content or not content.strip():
        return None
    # A recognized Plex lyrics envelope is authoritative: an empty `Lyrics` list means
    # the track has no lyrics, and the raw JSON must not be re-sniffed as plain text.
    if _is_plex_lyrics_json(content):
        return _lyrics_from_plex_json(content)
    if _LRC_TIMESTAMP_RE.search(content):
        return content.strip(), True
    return content.strip(), False


def is_library_scan_finished(notification: dict[str, Any]) -> bool:
    """
    Return whether a Plex server notification reports that a library scan finished.

    :param notification: A decoded message from the Plex notification websocket.
    """
    container = notification.get("NotificationContainer", {})
    if container.get("type") != "activity":
        return False
    return any(
        entry.get("event") == "ended"
        and entry.get("Activity", {}).get("type") == "library.update.section"
        for entry in container.get("ActivityNotification", [])
    )


def _get_machine_id(plex_url: str, session: requests.Session) -> str:
    """
    Return the machine identifier of the Plex server that answers at this address.

    :param plex_url: Base URL of the Plex server, e.g. http://192.168.1.77:32400.
    :param session: The requests session used to reach the server.
    :raises PlexServerAccessError: The answer holds no machine identifier.
    :raises requests.RequestException: The server could not be reached.
    """
    # /identity is served without authentication
    response = session.get(
        f"{plex_url}/identity",
        headers={"Accept": "application/json"},
        timeout=SERVER_CONNECT_TIMEOUT,
    )
    response.raise_for_status()
    try:
        return str(response.json()["MediaContainer"]["machineIdentifier"])
    except (ValueError, LookupError, TypeError) as err:
        raise PlexServerAccessError("The Plex server did not report its identity") from err


def _account_server_resources(
    auth_token: str, myplex_account: MyPlexAccount | None
) -> list[MyPlexResource]:
    """
    Return the account's plex.tv resources that are Plex servers.

    :param auth_token: The account-level MyPlex token.
    :param myplex_account: An already-authenticated MyPlexAccount to reuse, if available.
    :raises PlexServerAccessError: plex.tv did not list the account's servers.
    """
    try:
        account = myplex_account or MyPlexAccount(token=auth_token)
        resources = account.resources()
    except PlexApiException as err:
        raise PlexServerAccessError("plex.tv did not list the servers of this account") from err
    # another app using the server's own token can make plex.tv list it as provides="sync"
    return [
        r
        for r in resources
        if "server" in (r.provides or "") or (r.owned and r.product == "Plex Media Server")
    ]


def _find_account_server(
    auth_token: str, server_id: str, myplex_account: MyPlexAccount | None
) -> tuple[MyPlexResource, str]:
    """
    Return the account's plex.tv resource of a server and the token to connect to it with.

    :param auth_token: The account-level MyPlex token.
    :param server_id: The server's machine identifier.
    :param myplex_account: An already-authenticated MyPlexAccount to reuse, if available.
    :raises PlexServerAccessError: The account has no verified token for this server.
    """
    resources = _account_server_resources(auth_token, myplex_account)
    resource = next((r for r in resources if r.clientIdentifier == server_id), None)
    if resource is None:
        raise PlexServerAccessError("This Plex account has no access to this Plex server")
    if resource.owned:
        return resource, auth_token
    if not resource.accessToken:
        raise PlexServerAccessError("plex.tv returned no access token for this Plex server")
    return resource, str(resource.accessToken)


def _connection_urls(resource: MyPlexResource) -> list[str]:
    """
    Return the addresses to try for a server, most preferred first.

    :param resource: The plex.tv resource of the server.
    """
    # plain http would send the token unencrypted, which is only acceptable on the local
    # network: tried at once, a remote address answering over http could get it even where
    # https works
    local_urls: list[str] = resource.preferred_connections(locations=["local"])
    # ssl=True leaves in an address that plex.tv itself lists as http
    remote_urls = [
        url
        for url in resource.preferred_connections(ssl=True, locations=["remote", "relay"])
        if url.startswith("https://")
    ]
    return local_urls + remote_urls


def _connect_verified(
    plex_url: str, server_id: str, server_token: str, session: requests.Session
) -> PlexServer:
    """
    Connect to the Plex server at this address, if it is the given server.

    :param plex_url: Base URL of the Plex server.
    :param server_id: The machine identifier the server must have.
    :param server_token: The token to authenticate against the server with.
    :param session: The requests session used to reach the server.
    :raises PlexServerAccessError: Another server answers at this address.
    """
    # a LAN or Docker address can belong to another server here, which must not get the token
    if _get_machine_id(plex_url, session) != server_id:
        raise PlexServerAccessError("Another Plex server answers at this address")
    return PlexServer(plex_url, server_token, session=session)


def _music_sections(plex_server: PlexServer) -> list[PlexSectionInfo]:
    """Return the music sections of a connected Plex server."""
    results: list[PlexSectionInfo] = []
    for media_section in cast("list[PlexLibrarySection]", plex_server.library.sections()):
        if media_section.type != PlexMusicSection.TYPE:
            continue
        results.append(
            PlexSectionInfo(
                display_name=f"{plex_server.friendlyName} / {media_section.title}",
                section_title=media_section.title,
                server_name=plex_server.friendlyName,
                section_type=media_section.type,
                is_tracking_progress=_library_tracks_progress(media_section),
            )
        )
    return results


def _is_plex_lyrics_json(content: str) -> bool:
    """
    Check whether content is a Plex ``MediaContainer`` lyrics envelope.

    :param content: The raw lyric stream body to sniff.
    """
    try:
        data = json.loads(content)
    except ValueError, TypeError:
        return False
    return isinstance(data, dict) and isinstance(data.get("MediaContainer"), dict)


def _lyrics_from_plex_json(content: str) -> tuple[str, bool] | None:
    """
    Parse Plex structured JSON lyrics into ``(lyrics, is_synced)`` or None.

    :param content: The raw lyric stream body to parse as JSON.
    """
    try:
        data = json.loads(content)
    except ValueError, TypeError:
        return None
    if not isinstance(data, dict):
        return None
    container = data.get("MediaContainer")
    if not isinstance(container, dict):
        return None
    lyrics_objs = container.get("Lyrics")
    if not isinstance(lyrics_objs, list) or not lyrics_objs:
        return None
    raw_lines = lyrics_objs[0].get("Line") if isinstance(lyrics_objs[0], dict) else None
    if not isinstance(raw_lines, list):
        return None
    lrc_lines: list[str] = []
    plain_lines: list[str] = []
    synced = False
    for raw_line in raw_lines:
        spans = raw_line.get("Span") if isinstance(raw_line, dict) else None
        if not isinstance(spans, list):
            lrc_lines.append("")
            plain_lines.append("")
            continue
        text = "".join(span.get("text") or "" for span in spans if isinstance(span, dict))
        plain_lines.append(text)
        start_offset = spans[0].get("startOffset") if spans and isinstance(spans[0], dict) else None
        if isinstance(start_offset, int) and not isinstance(start_offset, bool):
            synced = True
            lrc_lines.append(f"[{_ms_to_lrc_timestamp(start_offset)}]{text}")
        else:
            lrc_lines.append(text)
    if synced:
        return "\n".join(lrc_lines), True
    plain = "\n".join(plain_lines).strip()
    return (plain, False) if plain else None


def _ms_to_lrc_timestamp(milliseconds: int) -> str:
    """
    Format a millisecond offset as an LRC ``mm:ss.cc`` timestamp body.

    :param milliseconds: The offset from the start of the track, in milliseconds.
    """
    minutes, remainder = divmod(max(milliseconds, 0), 60000)
    seconds, remainder = divmod(remainder, 1000)
    return f"{minutes:02d}:{seconds:02d}.{remainder // 10:02d}"
