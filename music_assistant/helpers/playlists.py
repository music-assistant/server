"""Helpers for parsing (online and offline) playlists."""

from __future__ import annotations

import configparser
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import urlparse

from aiohttp import ClientTimeout, client_exceptions
from music_assistant_models.enums import (
    ContentType,
    ExternalID,
    ImageType,
    MediaType,
    ProviderType,
)
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.helpers import create_uri, get_global_cache_value
from music_assistant_models.media_items import (
    Artist,
    Audiobook,
    AudioFormat,
    ItemMapping,
    MediaItem,
    MediaItemImage,
    MediaItemType,
    PodcastEpisode,
    ProviderMapping,
    Radio,
    SoundEffect,
    Track,
    UniqueList,
)

from music_assistant.constants import CONF_PROVIDERS
from music_assistant.helpers.aiohttp_client import encoded_request_url
from music_assistant.helpers.external_ids import normalize_external_id
from music_assistant.helpers.uri import BUILTIN_URL_SCHEMES
from music_assistant.helpers.util import detect_charset, try_parse_int

if TYPE_CHECKING:
    from aiohttp import StreamReader

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.music_provider import MusicProvider


LOGGER = logging.getLogger(__name__)
HLS_CONTENT_TYPES = ("application/vnd.apple.mpegurl",)
# an m3u type carries a plain playlist or HLS: the playlist body tells them apart
PLAYLIST_CONTENT_TYPES = (
    "audio/x-mpegurl",
    "audio/mpegurl",
    "application/x-mpegurl",
    "audio/x-scpls",
)
FIELD_SEPARATOR = "||"
# every character str.splitlines() treats as a line boundary: one of these inside a
# title, name or path splits the entry over two lines, and the tail is read back as a
# separate (bogus) playlist entry that can never be resolved
_LINE_BREAK_CHARS: Final[str] = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_LINE_BREAK_TABLE: Final = str.maketrans(dict.fromkeys(_LINE_BREAK_CHARS, " "))
# playlists are small text files: cap the read so a stream served under a
# playlist content-type does not pull an endless body into memory
MAX_PLAYLIST_SIZE = 64 * 1024
PLAYLIST_READ_TIMEOUT = 5
# the only image references a playlist file may contribute: fetched over http(s) or inline
_REMOTE_IMAGE_PREFIXES: Final[tuple[str, ...]] = ("http://", "https://", "data:image")


class IsHLSPlaylist(InvalidDataError):
    """The playlist from an HLS stream and should not be parsed."""


# --------------------------------------------------------------------------- #
#  Dataclasses for M3U extended tags (shared between parsing and generation)   #
# --------------------------------------------------------------------------- #


@dataclass
class ProviderMappingInfo:
    """Provider mapping stored as #EXTPROV in M3U files."""

    domain: str
    item_id: str
    instance_id: str = ""
    content_type: str = ""
    sample_rate: int = 0
    bit_depth: int = 0
    bit_rate: int = 0


@dataclass
class ImageInfo:
    """Image metadata stored as #EXTIMG in M3U files."""

    type: str
    path: str
    provider: str
    remotely_accessible: bool = False


@dataclass
class ArtistInfo:
    """Artist metadata stored as #EXTARTIST in M3U files."""

    name: str
    provider_domain: str
    item_id: str
    provider_instance: str


@dataclass
class AlbumInfo:
    """Album metadata stored as #EXTALBUM in M3U files."""

    name: str
    provider_domain: str
    item_id: str
    provider_instance: str
    version: str = ""


@dataclass
class PodcastInfo:
    """Podcast metadata stored as #EXTPODCAST in M3U files."""

    name: str
    provider_domain: str
    item_id: str
    provider_instance: str


@dataclass
class PlaylistItem:
    """Single entry in an M3U playlist. Used for both parsing and generation."""

    path: str
    length: str | None = None
    title: str | None = None
    stream_info: dict[str, str] | None = None
    key: str | None = None
    metadata: dict[str, str] | None = None
    providers: list[ProviderMappingInfo] = field(default_factory=list)
    images: list[ImageInfo] = field(default_factory=list)
    artists: list[ArtistInfo] = field(default_factory=list)
    album: AlbumInfo | None = None
    podcast: PodcastInfo | None = None

    @property
    def is_url(self) -> bool:
        """Return True if the path looks like a valid URL."""
        result = urlparse(self.path)
        return all([result.scheme, result.netloc])


# --------------------------------------------------------------------------- #
#  Parsing helpers                                                             #
# --------------------------------------------------------------------------- #


def parse_extinf_title(title: str | None) -> tuple[str | None, str | None]:
    """Split "Artist - Title" into (artist, title). Returns (None, title) if no separator."""
    if not title:
        return None, None
    if " - " in title:
        artist, track_title = title.split(" - ", 1)
        return artist.strip(), track_title.strip()
    return None, title.strip()


def parse_m3u(m3u_data: str) -> list[PlaylistItem]:  # noqa: PLR0915
    """
    Parse M3U/M3U8 data into a list of PlaylistItem entries.

    Supports standard tags (#EXTINF, #EXT-X-STREAM-INF, #EXT-X-KEY) and
    Music Assistant extensions (#EXTMA, #EXTPROV, #EXTIMG etc.).
    """
    m3u_lines = m3u_data.splitlines()
    playlist: list[PlaylistItem] = []

    # per-entry accumulators (reset after each path line)
    length = None
    title = None
    stream_info: dict[str, str] | None = None
    key = None
    metadata: dict[str, str] | None = None
    providers: list[ProviderMappingInfo] = []
    images: list[ImageInfo] = []
    artists: list[ArtistInfo] = []
    album: AlbumInfo | None = None
    podcast: PodcastInfo | None = None

    for line in m3u_lines:
        line = line.strip()  # noqa: PLW2901
        if line.startswith("#EXTINF:"):
            info = line.split("#EXTINF:")[1].split(",", 1)
            if len(info) != 2:
                continue
            length = info[0].strip()
            if length == "-1":
                length = None
            title = info[1].strip()
        elif line.startswith("#EXT-X-STREAM-INF:"):
            stream_info = _parse_hls_stream_info(line)
        elif line.startswith("#EXT-X-KEY:"):
            key = _parse_hls_key(line, key)
        elif line.startswith("#EXTMA:"):
            metadata = _parse_extma_line(line)
        elif line.startswith("#EXTPROV:"):
            if prov_info := _parse_extprov_line(line):
                providers.append(prov_info)
        elif line.startswith("#EXTIMG:"):
            if img_info := _parse_extimg_line(line):
                images.append(img_info)
        elif line.startswith("#EXTARTIST:"):
            if artist_info := _parse_extartist_line(line):
                artists.append(artist_info)
        elif line.startswith("#EXTALBUM:"):
            album = _parse_extalbum_line(line)
        elif line.startswith("#EXTPODCAST:"):
            podcast = _parse_extpodcast_line(line)
        elif line.startswith("#"):
            continue
        elif line:
            filepath = line.replace("%20", " ").replace("\\", "/")
            playlist.append(
                PlaylistItem(
                    path=filepath,
                    length=length,
                    title=title,
                    stream_info=stream_info,
                    key=key,
                    metadata=metadata,
                    providers=providers,
                    images=images,
                    artists=artists,
                    album=album,
                    podcast=podcast,
                )
            )
            # reset accumulators
            length = None
            title = None
            stream_info = None
            metadata = None
            providers = []
            images = []
            artists = []
            album = None
            podcast = None

    return playlist


def parse_m3u_playlist_name(m3u_data: str) -> str | None:
    """Extract the playlist name from an M3U #PLAYLIST directive."""
    for line in m3u_data.splitlines():
        line = line.strip()  # noqa: PLW2901
        if line.startswith("#PLAYLIST:"):
            return line.split("#PLAYLIST:", 1)[1].strip()
    return None


def parse_m3u_playlist_image(m3u_data: str) -> str | None:
    """
    Extract the playlist cover image from an M3U #EXTIMG directive.

    Looks for a simple #EXTIMG:url line before the first track entry.
    This is a de facto standard for playlist-level cover images.
    """
    for line in m3u_data.splitlines():
        line = line.strip()  # noqa: PLW2901
        if not line or line.startswith(("#EXTM3U", "#PLAYLIST:")):
            continue
        # stop at first track entry or track-level metadata
        if not line.startswith("#"):
            break
        if line.startswith(("#EXTINF:", "#EXTMA:", "#EXTPROV:")):
            break
        # simple playlist-level image (just URL, no field separator)
        if line.startswith("#EXTIMG:") and FIELD_SEPARATOR not in line:
            return line.split("#EXTIMG:", 1)[1].strip()
    return None


def parse_pls(pls_data: str) -> list[PlaylistItem]:
    """Parse a PLS playlist file into PlaylistItem entries."""
    pls_parser = configparser.ConfigParser(strict=False)
    try:
        pls_parser.read_string(pls_data, "playlist")
    except configparser.Error as err:
        raise InvalidDataError("Can't parse playlist") from err

    if "playlist" not in pls_parser:
        raise InvalidDataError("Invalid playlist")

    try:
        num_entries = pls_parser.getint("playlist", "NumberOfEntries")
    except (configparser.NoOptionError, ValueError) as err:
        raise InvalidDataError("Invalid NumberOfEntries in playlist") from err

    playlist_section = pls_parser["playlist"]
    playlist: list[PlaylistItem] = []
    for entry in range(1, num_entries + 1):
        file_option = f"File{entry}"
        if file_option not in playlist_section:
            continue
        itempath = playlist_section[file_option]
        length = playlist_section.get(f"Length{entry}")
        playlist.append(
            PlaylistItem(
                length=length if length and length != "-1" else None,
                title=playlist_section.get(f"Title{entry}"),
                path=itempath,
            )
        )
    return playlist


async def read_playlist_body(content: StreamReader) -> bytes:
    """
    Read a playlist body, up to MAX_PLAYLIST_SIZE bytes.

    :param content: Response body to read from.
    """
    # a single read returns whatever happens to be buffered, so a playlist spread over
    # several chunks would otherwise be parsed truncated
    raw_data = bytearray()
    while len(raw_data) < MAX_PLAYLIST_SIZE:
        chunk = await content.read(MAX_PLAYLIST_SIZE - len(raw_data))
        if not chunk:
            break
        raw_data += chunk
    return bytes(raw_data)


async def parse_playlist_data(
    url: str, raw_data: bytes, charset: str | None = None, raise_on_hls: bool = True
) -> list[PlaylistItem]:
    """
    Parse the raw body of an M3U or PLS playlist into entries.

    :param url: URL the body was fetched from, used to pick the playlist flavour.
    :param raw_data: Raw (undecoded) playlist body.
    :param charset: Charset declared by the server, if any.
    :param raise_on_hls: Raise IsHLSPlaylist for an HLS media playlist.
    """
    encoding = await detect_charset(raw_data, preferred=charset)
    playlist_data = raw_data.decode(encoding, errors="replace")

    if (
        raise_on_hls
        and ("#EXT-X-VERSION:" in playlist_data or "#EXT-X-TARGETDURATION:" in playlist_data)
    ) or "#EXT-X-STREAM-INF:" in playlist_data:
        raise IsHLSPlaylist

    if urlparse(url).path.endswith("pls") or "[playlist]" in playlist_data:
        playlist = parse_pls(playlist_data)
    else:
        playlist = parse_m3u(playlist_data)

    if not playlist:
        msg = f"Empty playlist {url}"
        raise InvalidDataError(msg)

    return playlist


async def fetch_playlist(
    mass: MusicAssistant, url: str, raise_on_hls: bool = True
) -> list[PlaylistItem]:
    """Fetch and parse a remote M3U or PLS playlist."""
    try:
        async with mass.http_session.get(
            encoded_request_url(url),
            allow_redirects=True,
            timeout=ClientTimeout(total=PLAYLIST_READ_TIMEOUT),
        ) as resp:
            # an error page is still a body: its markup would otherwise parse into entries
            resp.raise_for_status()
            raw_data = await read_playlist_body(resp.content)
            charset = resp.charset
    except TimeoutError as err:
        msg = f"Timeout while fetching playlist {url}"
        raise InvalidDataError(msg) from err
    except client_exceptions.ClientError as err:
        msg = f"Error while fetching playlist {url}"
        raise InvalidDataError(msg) from err

    return await parse_playlist_data(url, raw_data, charset, raise_on_hls)


# --------------------------------------------------------------------------- #
#  Generation                                                                  #
# --------------------------------------------------------------------------- #


def sanitize_m3u_value(value: str) -> str:
    """
    Replace line breaks in a value so it stays on a single line in an M3U file.

    :param value: Raw value (name, title, path or URL) about to be written to an M3U line.
    """
    return value.translate(_LINE_BREAK_TABLE)


def sanitize_playlist_filename(name: str) -> str:
    """Return the playlist name made safe to use as a file name."""
    sanitized = re.sub(r'[<>:"/\\|?*]', "_", name)
    sanitized = sanitized.strip(" .")
    return sanitized or "untitled"


def escape_markdown(value: str, table: bool = False) -> str:
    """
    Escape provider text before adding it to a Markdown import/migration report.

    :param value: Raw provider text (name, title or error message) to escape.
    :param table: Whether the value is placed inside a Markdown table cell.
    """
    value = value.replace("\r\n", "\n").translate(_LINE_BREAK_TABLE).replace("\\", "\\\\")
    for character in ("`", "*", "_", "[", "]", "<", ">"):
        value = value.replace(character, f"\\{character}")
    return value.replace("|", "\\|") if table else value


def generate_m3u(
    playlist_name: str,
    items: Sequence[PlaylistItem],
    playlist_image_url: str | None = None,
) -> str:
    """
    Generate an M3U8 playlist string from PlaylistItem entries.

    :param playlist_name: Human-readable name (written as #PLAYLIST directive).
    :param items: Entries to write. Only fields that are set are emitted.
    :param playlist_image_url: Optional playlist cover image URL.
    """
    # every value goes through sanitize_m3u_value: a line break inside a title or name
    # (they do occur in provider metadata and file tags) would otherwise split the entry
    # over two lines, and the tail would be read back as an unresolvable entry
    clean = sanitize_m3u_value
    # Playlist-level image using #EXTIMG directive (de facto standard for playlist covers)
    lines: list[str] = ["#EXTM3U"]
    if playlist_image_url:
        lines.append(f"#EXTIMG:{clean(playlist_image_url)}")
    lines.append(f"#PLAYLIST:{clean(playlist_name)}")
    sep = FIELD_SEPARATOR
    for item in items:
        if item.metadata:
            pairs = sep.join(f"{clean(k)}={clean(v)}" for k, v in item.metadata.items())
            lines.append(f"#EXTMA:{pairs}")
        for prov in item.providers:
            fields = [
                clean(prov.domain),
                clean(prov.item_id),
                clean(prov.instance_id),
                clean(prov.content_type),
                str(prov.sample_rate),
                str(prov.bit_depth),
                str(prov.bit_rate),
            ]
            lines.append(f"#EXTPROV:{sep.join(fields)}")
        for artist in item.artists:
            fields = [
                clean(artist.name),
                clean(artist.provider_domain),
                clean(artist.item_id),
                clean(artist.provider_instance),
            ]
            lines.append(f"#EXTARTIST:{sep.join(fields)}")
        if item.album:
            fields = [
                clean(item.album.name),
                clean(item.album.provider_domain),
                clean(item.album.item_id),
                clean(item.album.provider_instance),
                clean(item.album.version),
            ]
            lines.append(f"#EXTALBUM:{sep.join(fields)}")
        if item.podcast:
            fields = [
                clean(item.podcast.name),
                clean(item.podcast.provider_domain),
                clean(item.podcast.item_id),
                clean(item.podcast.provider_instance),
            ]
            lines.append(f"#EXTPODCAST:{sep.join(fields)}")
        for img in item.images:
            remotely = "true" if img.remotely_accessible else "false"
            fields = [clean(img.type), clean(img.path), clean(img.provider), remotely]
            lines.append(f"#EXTIMG:{sep.join(fields)}")
        if item.title is not None:
            # -1 is the M3U convention for unknown length; without it an entry without
            # duration (such as a radio station) loses its title on every rewrite
            length = item.length if item.length is not None else -1
            lines.append(f"#EXTINF:{length},{clean(item.title)}")
        lines.append(clean(item.path))
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
#  Media item construction from playlist metadata                              #
# --------------------------------------------------------------------------- #


def construct_media_item_from_playlist_item(
    item: PlaylistItem,
    mass: MusicAssistant,
    default_media_type: MediaType = MediaType.TRACK,
) -> MediaItemType | None:
    """
    Construct a MediaItem from a PlaylistItem's stored metadata.

    Resolves provider mappings by instance_id first (free dict lookup),
    falling back to domain if the instance no longer exists.

    :param item: Parsed PlaylistItem with metadata, providers, and images.
    :param mass: MusicAssistant instance for provider resolution.
    :param default_media_type: Media type to build when the entry's #EXTMA metadata
        holds no usable media_type.
    """
    metadata = item.metadata or {}
    try:
        media_type = MediaType(metadata.get("media_type", default_media_type.value))
    except ValueError:
        media_type = default_media_type
    name = metadata.get("name") or item.title or item.path
    duration = try_parse_int(item.length, default=None) if item.length else None

    provider_mappings = _resolve_provider_mappings(item, mass)
    if not provider_mappings and item.path.startswith(BUILTIN_URL_SCHEMES):
        # an item without any mapping never reaches library_add, leaving an unplayable
        # library entry, so a plain stream URL is mapped to the provider that serves it
        provider_mappings = _builtin_fallback_mappings(item.path, mass)
    external_ids = _collect_external_ids(metadata)

    # a set has no order, so sort to keep the chosen mapping stable across runs
    sorted_mappings = sorted(provider_mappings, key=lambda pm: (pm.provider_instance, pm.item_id))
    first_provider = next(
        (pm for pm in sorted_mappings if pm.available),
        next(iter(sorted_mappings), None),
    )
    # prefer the instance over the domain: a domain resolves to whichever instance of it
    # happens to be loaded first, which is the wrong one when several are configured
    item_provider = (
        (first_provider.provider_instance or first_provider.provider_domain)
        if first_provider
        else "builtin"
    )
    item_id = first_provider.item_id if first_provider else item.path

    media_item: MediaItemType
    if media_type == MediaType.SOUND_EFFECT:
        media_item = SoundEffect(
            item_id=item_id,
            provider=item_provider,
            name=name,
            provider_mappings=provider_mappings,
            external_ids=external_ids,
        )
        if duration is not None:
            media_item.duration = duration
    elif media_type == MediaType.RADIO:
        media_item = Radio(
            item_id=item_id,
            provider=item_provider,
            name=name,
            provider_mappings=provider_mappings,
            external_ids=external_ids,
        )
    elif media_type == MediaType.PODCAST_EPISODE:
        if not item.podcast:
            return None
        p_provider = item.podcast.provider_domain or item_provider
        p_item_id = item.podcast.item_id or item.podcast.name
        podcast_mapping = ItemMapping(
            item_id=p_item_id,
            provider=p_provider,
            name=item.podcast.name,
            media_type=MediaType.PODCAST,
        )
        media_item = PodcastEpisode(
            item_id=item_id,
            provider=item_provider,
            name=name,
            position=0,
            provider_mappings=provider_mappings,
            podcast=podcast_mapping,
            external_ids=external_ids,
        )
        if duration is not None:
            media_item.duration = duration
    elif media_type == MediaType.AUDIOBOOK:
        media_item = Audiobook(
            item_id=item_id,
            provider=item_provider,
            name=name,
            provider_mappings=provider_mappings,
            authors=UniqueList(
                metadata.get("authors", "").split("; ") if metadata.get("authors") else []
            ),
            narrators=UniqueList(
                metadata.get("narrators", "").split("; ") if metadata.get("narrators") else []
            ),
            external_ids=external_ids,
        )
        if duration is not None:
            media_item.duration = duration
    else:
        media_item = _construct_track(
            item,
            metadata,
            item_id,
            item_provider,
            name,
            duration,
            provider_mappings,
            external_ids,
            mass,
        )

    for img in item.images:
        try:
            image_type = ImageType(img.type)
        except ValueError:
            continue
        # nothing in the file proves who owns a path, so only remote references from builtin
        # or a loaded provider are imported, plus paths a loaded provider explicitly accepts
        prov = mass.get_provider(img.provider)
        is_remote = img.path.startswith(_REMOTE_IMAGE_PREFIXES)
        if not (
            (img.provider == "builtin" or prov is not None)
            if is_remote
            else (prov is not None and prov.accepts_stored_image_path(img.path))
        ):
            LOGGER.debug("Skipping playlist image %s of provider %s", img.path, img.provider)
            continue
        media_item.metadata.add_image(
            MediaItemImage(
                type=image_type,
                path=img.path,
                provider=img.provider,
                # a path only its provider can resolve is never reachable by a client itself
                remotely_accessible=is_remote and img.remotely_accessible,
            )
        )
    return media_item


def validate_playlist_block_move(
    length: int, positions: Sequence[int], to_position: int
) -> list[int]:
    """
    Return the positions of a block move in playlist order, after checking they fit.

    :param length: The number of items in the playlist.
    :param positions: The current positions of the items to move, 1-based.
    :param to_position: The position of the block's first item after the move, 1-based.
    :raises InvalidDataError: A position is outside the playlist, or the block does not fit.
    """
    selected = sorted(set(positions))
    if not selected:
        raise InvalidDataError("No playlist positions to move")
    if len(selected) != len(positions):
        raise InvalidDataError("Each playlist position can only be moved once")
    if selected[0] < 1 or selected[-1] > length:
        msg = f"Position out of range for a playlist of {length} item(s)"
        raise InvalidDataError(msg)
    if not 1 <= to_position <= length - len(selected) + 1:
        msg = f"{len(selected)} item(s) do not fit at position {to_position} of {length}"
        raise InvalidDataError(msg)
    return selected


def move_playlist_block[ItemT](
    items: Sequence[ItemT], positions: Sequence[int], to_position: int
) -> list[ItemT]:
    """
    Return the items of a playlist after moving some of them as one block.

    The moved items keep their order and the block starts at to_position.

    :param items: The playlist items, in order.
    :param positions: The current positions of the items to move, 1-based.
    :param to_position: The position of the block's first item after the move, 1-based.
    :raises InvalidDataError: A position is outside the playlist, or the block does not fit.
    """
    selected = validate_playlist_block_move(len(items), positions, to_position)
    chosen = set(selected)
    moved = [items[position - 1] for position in selected]
    rest = [item for position, item in enumerate(items, start=1) if position not in chosen]
    return rest[: to_position - 1] + moved + rest[to_position - 1 :]


def playlist_block_move_steps(
    length: int, positions: Sequence[int], to_position: int
) -> list[tuple[int, int]]:
    """
    Return the single-track moves that together move some tracks as one block.

    Each step is a (from_position, to_position) pair, both 1-based, where to_position is
    the track's final position; the steps apply in order.

    :param length: The number of tracks in the playlist.
    :param positions: The current positions of the tracks to move, 1-based.
    :param to_position: The position of the block's first track after the move, 1-based.
    :raises InvalidDataError: A position is outside the playlist, or the block does not fit.
    """
    selected = validate_playlist_block_move(length, positions, to_position)
    chosen = set(selected)
    # Track every item by its original position. Each selected item is placed right after
    # the item that precedes it in the result (the item before the block, then the item
    # moved before it), which only ever moves selected items and keeps the others in order.
    current = list(range(1, length + 1))
    rest = [position for position in current if position not in chosen]
    previous = rest[to_position - 2] if to_position > 1 else None
    steps: list[tuple[int, int]] = []
    for original in selected:
        source = current.index(original)
        current.pop(source)
        target = 0 if previous is None else current.index(previous) + 1
        current.insert(target, original)
        if target != source:
            steps.append((source + 1, target + 1))
        previous = original
    return steps


def _resolve_provider_mappings(item: PlaylistItem, mass: MusicAssistant) -> set[ProviderMapping]:
    """Resolve provider mappings from playlist item, checking loaded providers."""
    provider_mappings: set[ProviderMapping] = set()
    loaded_instances = {
        p.instance_id for p in item.providers if p.instance_id and mass.get_provider(p.instance_id)
    }
    for prov_info in item.providers:
        prov = None
        if prov_info.instance_id:
            prov = mass.get_provider(prov_info.instance_id)
        if not prov:
            prov = mass.get_provider(prov_info.domain)
            # item ids can differ per instance, so don't move this one onto an instance that
            # has its own line in this entry, nor onto another file source unless it is the only one
            if prov and (
                prov.instance_id in loaded_instances
                or (
                    prov.type == ProviderType.MUSIC
                    and not cast("MusicProvider", prov).is_streaming_provider
                    and _count_configured_sources(mass, prov.domain) > 1
                )
            ):
                prov = None
        audio_format = AudioFormat(
            content_type=ContentType.try_parse(prov_info.content_type),
            sample_rate=prov_info.sample_rate,
            bit_depth=prov_info.bit_depth,
            bit_rate=prov_info.bit_rate,
        )
        provider_mappings.add(
            ProviderMapping(
                item_id=prov_info.item_id,
                provider_domain=prov.domain if prov else prov_info.domain,
                provider_instance=prov.instance_id if prov else prov_info.instance_id,
                available=prov is not None,
                audio_format=audio_format,
            )
        )
    return provider_mappings


def _count_configured_sources(mass: MusicAssistant, domain: str) -> int:
    """Return how many provider instances of the domain are configured, loaded or not."""
    return sum(
        conf.get("domain") == domain for conf in mass.config.get(CONF_PROVIDERS, {}).values()
    )


def _builtin_fallback_mappings(path: str, mass: MusicAssistant) -> set[ProviderMapping]:
    """Return the builtin mapping for a stream URL, which builtin takes as its item_id."""
    prov = mass.get_provider("builtin")
    return {
        ProviderMapping(
            item_id=path,
            provider_domain="builtin",
            provider_instance=prov.instance_id if prov else "builtin",
            available=prov is not None,
        )
    }


def _collect_external_ids(metadata: dict[str, str]) -> set[tuple[ExternalID, str]]:
    """Collect external IDs (ISRC, MusicBrainz) from metadata dict."""
    external_ids: set[tuple[ExternalID, str]] = set()
    if isrc := metadata.get("isrc"):
        external_ids.add((ExternalID.ISRC, isrc))
    if mbid := metadata.get("mbid"):
        external_ids.add((ExternalID.MB_RECORDING, mbid))
    # MB_TRACK pins a specific release, unlike MB_RECORDING.
    if mb_track := metadata.get("mb_track"):
        external_ids.add((ExternalID.MB_TRACK, mb_track))
    return external_ids


def _artist_provider(info: ArtistInfo, item_provider: str, mass: MusicAssistant) -> str:
    """Return the provider instance or domain an entry's artist is on."""
    artist_provider = info.provider_domain or item_provider
    provider = mass.get_provider(artist_provider, return_unavailable=True)
    if (
        provider
        and provider.type == ProviderType.MUSIC
        and cast("MusicProvider", provider).is_streaming_provider
    ):
        # accounts of a streaming service share its catalog, so an artist has the same uri
        # in the entries of each of them
        return provider.domain
    return artist_provider


def _construct_track(
    item: PlaylistItem,
    metadata: dict[str, str],
    item_id: str,
    item_provider: str,
    name: str,
    duration: int | None,
    provider_mappings: set[ProviderMapping],
    external_ids: set[tuple[ExternalID, str]],
    mass: MusicAssistant,
) -> Track:
    """Construct a Track from playlist item data, including artists and album."""
    artists: UniqueList[Artist | ItemMapping] = UniqueList()
    for artist_info in item.artists:
        artist_provider = _artist_provider(artist_info, item_provider, mass)
        artist_item_id = artist_info.item_id or artist_info.name
        artists.append(
            ItemMapping(
                item_id=artist_item_id,
                provider=artist_provider,
                name=artist_info.name,
                media_type=MediaType.ARTIST,
            )
        )
    album_mapping: ItemMapping | None = None
    if item.album:
        # Prefer the captured instance when it exists locally; otherwise fall back to
        # the domain so sibling instances can be tried later.
        album_provider = item.album.provider_instance or item.album.provider_domain or item_provider
        if (
            item.album.provider_instance
            and item.album.provider_domain
            and not mass.get_provider(item.album.provider_instance, return_unavailable=True)
        ):
            album_provider = item.album.provider_domain
        album_item_id = item.album.item_id or item.album.name
        album_year = metadata.get("album_year", "")
        album_mapping = ItemMapping(
            item_id=album_item_id,
            provider=album_provider,
            name=item.album.name,
            version=item.album.version,
            year=int(album_year) if album_year.isdecimal() else None,
            media_type=MediaType.ALBUM,
        )
    track = Track(
        item_id=item_id,
        provider=item_provider,
        name=name,
        version=metadata.get("version", ""),
        artists=artists,
        album=album_mapping,
        provider_mappings=provider_mappings,
        external_ids=external_ids,
    )
    if duration is not None:
        track.duration = duration
    return track


# --------------------------------------------------------------------------- #
#  Media item to playlist dataclass helpers                                    #
# --------------------------------------------------------------------------- #


def _provider_mapping_sort_key(mapping: ProviderMapping) -> tuple[bool, int, str, str, str]:
    """Sort key ranking available, higher-quality mappings first, tie-broken deterministically."""
    return (
        not mapping.available,
        -mapping.quality,
        mapping.provider_domain,
        mapping.provider_instance,
        mapping.item_id,
    )


def _select_provider_mapping(
    provider_mappings: set[ProviderMapping] | None, preferred_instance: str | None
) -> ProviderMapping | None:
    """
    Pick the mapping to serialize for a related-item reference (album, artist, podcast).

    Prefers ``preferred_instance`` when present and otherwise picks deterministically.

    :param provider_mappings: The related item's provider mappings, if any.
    :param preferred_instance: Provider instance to prefer among the mappings.
    """
    if not provider_mappings:
        return None
    return min(
        provider_mappings,
        key=lambda m: (m.provider_instance != preferred_instance, *_provider_mapping_sort_key(m)),
    )


def _reference_provider(
    full_item: MediaItem, provider: str, preferred_instance: str | None
) -> tuple[str, str]:
    """Return the domain and instance to serialize for a reference without mappings of its own."""
    # an account of a streaming service is found among the mappings of the item that holds the
    # reference; a local source is only known by its instance, as no other one has its items
    streaming = cast("set[str]", get_global_cache_value("streaming_providers") or set())
    mapping = _select_provider_mapping(
        {
            mapping
            for mapping in full_item.provider_mappings
            if mapping.provider_domain in streaming
            and provider in (mapping.provider_instance, mapping.provider_domain)
        },
        preferred_instance,
    )
    return (mapping.provider_domain, mapping.provider_instance) if mapping else (provider, provider)


def collect_artist_infos(
    full_item: MediaItem, preferred_instance: str | None = None
) -> list[ArtistInfo]:
    """
    Extract artist info from a media item for M3U serialization.

    :param full_item: Any MediaItem (Track, Radio, PodcastEpisode, Audiobook, etc.).
    :param preferred_instance: Provider instance to prefer among each artist's mappings.
    """
    artist_infos: list[ArtistInfo] = []
    if not hasattr(full_item, "artists") or not full_item.artists:
        return artist_infos
    for artist in full_item.artists:
        mapping = _select_provider_mapping(
            getattr(artist, "provider_mappings", None), preferred_instance
        )
        if mapping:
            a_domain = mapping.provider_domain
            a_item_id = mapping.item_id
            a_instance = mapping.provider_instance
        else:
            a_domain, a_instance = _reference_provider(
                full_item, artist.provider, preferred_instance
            )
            a_item_id = artist.item_id
        artist_infos.append(
            ArtistInfo(
                name=artist.name,
                provider_domain=a_domain,
                item_id=a_item_id,
                provider_instance=a_instance,
            )
        )
    return artist_infos


def collect_album_info(
    full_item: MediaItem, preferred_instance: str | None = None
) -> AlbumInfo | None:
    """
    Extract album info from a media item for M3U serialization.

    :param full_item: Any MediaItem (Track, Radio, PodcastEpisode, Audiobook, etc.).
    :param preferred_instance: Provider instance to prefer among the album's mappings.
    """
    if not hasattr(full_item, "album") or not full_item.album:
        return None
    album = full_item.album
    mapping = _select_provider_mapping(
        getattr(album, "provider_mappings", None), preferred_instance
    )
    if mapping:
        al_domain = mapping.provider_domain
        al_item_id = mapping.item_id
        al_instance = mapping.provider_instance
    else:
        al_domain, al_instance = _reference_provider(full_item, album.provider, preferred_instance)
        al_item_id = album.item_id
    return AlbumInfo(
        name=album.name,
        provider_domain=al_domain,
        item_id=al_item_id,
        provider_instance=al_instance,
        version=getattr(album, "version", "") or "",
    )


def collect_podcast_info(
    full_item: MediaItem, preferred_instance: str | None = None
) -> PodcastInfo | None:
    """
    Extract podcast info from a media item for M3U serialization.

    :param full_item: Any MediaItem (Track, Radio, PodcastEpisode, Audiobook, etc.).
    :param preferred_instance: Provider instance to prefer among the podcast's mappings.
    """
    if not hasattr(full_item, "podcast") or not full_item.podcast:
        return None
    podcast = full_item.podcast
    mapping = _select_provider_mapping(
        getattr(podcast, "provider_mappings", None), preferred_instance
    )
    if mapping:
        p_domain = mapping.provider_domain
        p_item_id = mapping.item_id
        p_instance = mapping.provider_instance
    else:
        p_domain = podcast.provider
        p_item_id = podcast.item_id
        p_instance = podcast.provider
    return PodcastInfo(
        name=podcast.name,
        provider_domain=p_domain,
        item_id=p_item_id,
        provider_instance=p_instance,
    )


def media_item_to_playlist_item(full_item: MediaItem) -> PlaylistItem:
    """
    Convert a MediaItem to a PlaylistItem with full M3U metadata.

    :param full_item: Any MediaItem (Track, Radio, PodcastEpisode, Audiobook, etc.).
    """
    # build M3U-compliant EXTINF title
    if hasattr(full_item, "artists") and full_item.artists:
        artist_names = ", ".join(a.name for a in full_item.artists)
        title = f"{artist_names} - {full_item.name}"
    elif hasattr(full_item, "podcast") and full_item.podcast:
        title = f"{full_item.podcast.name} - {full_item.name}"
    else:
        title = full_item.name

    duration = getattr(full_item, "duration", None)

    # Sort mappings deterministically and prefer available, higher-quality ones.
    sorted_mappings = sorted(full_item.provider_mappings, key=_provider_mapping_sort_key)
    mapped_instances = {prov_mapping.provider_instance for prov_mapping in sorted_mappings}

    # build EXTMA metadata
    metadata: dict[str, str] = {
        "media_type": full_item.media_type.value,
        "name": full_item.name,
    }
    if isinstance(full_item, Audiobook) and full_item.authors:
        metadata["authors"] = "; ".join(
            author.name if isinstance(author, Artist | ItemMapping) else author
            for author in full_item.authors
        )
    if isinstance(full_item, Audiobook) and full_item.narrators:
        metadata["narrators"] = "; ".join(
            narrator.name if isinstance(narrator, Artist | ItemMapping) else narrator
            for narrator in full_item.narrators
        )
    if full_item.version:
        metadata["version"] = full_item.version
    if isinstance(full_item, Track) and full_item.album and full_item.album.year:
        metadata["album_year"] = str(full_item.album.year)
    if isrc := _unambiguous_external_id(full_item, ExternalID.ISRC):
        metadata["isrc"] = isrc
    if mbid := _unambiguous_external_id(full_item, ExternalID.MB_RECORDING):
        metadata["mbid"] = mbid
    # Only export MB_TRACK when every mapping comes from one instance; mixed-instance
    # external IDs cannot prove the primary URI's exact release.
    if len(mapped_instances) <= 1 and (
        mb_track := _unambiguous_external_id(full_item, ExternalID.MB_TRACK)
    ):
        metadata["mb_track"] = mb_track

    # collect one provider mapping per instance (highest quality): instances of one
    # domain can belong to different users, who each need their own mapping to play it
    prov_infos: list[ProviderMappingInfo] = []
    seen_instances: set[str] = set()
    for prov_mapping in sorted_mappings:
        if prov_mapping.provider_instance in seen_instances:
            continue
        seen_instances.add(prov_mapping.provider_instance)
        prov_infos.append(
            ProviderMappingInfo(
                domain=prov_mapping.provider_domain,
                item_id=prov_mapping.item_id,
                instance_id=prov_mapping.provider_instance,
                content_type=prov_mapping.audio_format.content_type.value,
                sample_rate=prov_mapping.audio_format.sample_rate,
                bit_depth=prov_mapping.audio_format.bit_depth,
                bit_rate=prov_mapping.audio_format.bit_rate or 0,
            )
        )

    # primary URI = highest quality provider (or first if no mappings)
    if prov_infos:
        primary = prov_infos[0]
        primary_uri = create_uri(full_item.media_type, primary.domain, primary.item_id)
        preferred_instance = primary.instance_id
    else:
        primary_uri = full_item.uri or ""
        preferred_instance = None

    artist_infos = collect_artist_infos(full_item, preferred_instance=preferred_instance)
    album_info = collect_album_info(full_item, preferred_instance=preferred_instance)
    podcast_info = collect_podcast_info(full_item, preferred_instance=preferred_instance)

    # collect images, for a track the image of its album first as that is the image it shows
    item_images = UniqueList(full_item.metadata.images or [])
    if isinstance(full_item, Track) and full_item.album and full_item.album.image:
        item_images = UniqueList([full_item.album.image, *item_images])
    images = [
        ImageInfo(
            type=img.type.value,
            path=img.path,
            provider=img.provider,
            remotely_accessible=img.remotely_accessible,
        )
        for img in item_images
    ]

    return PlaylistItem(
        path=primary_uri,
        title=title,
        length=str(round(duration)) if duration else None,
        metadata=metadata,
        providers=prov_infos,
        images=images,
        artists=artist_infos,
        album=album_info,
        podcast=podcast_info,
    )


def _unambiguous_external_id(full_item: MediaItem, external_id_type: ExternalID) -> str | None:
    """
    Return an external ID value only when the item carries exactly one of that type.

    Mixed canonical values are treated as ambiguous and return ``None``.
    """
    canonical_values = {
        normalize_external_id(external_id_type, value)
        for current_type, value in full_item.external_ids
        if current_type == external_id_type
    }
    if len(canonical_values) == 1:
        return next(iter(canonical_values))
    return None


# --------------------------------------------------------------------------- #
#  Internal line parsers                                                       #
# --------------------------------------------------------------------------- #


def _parse_hls_stream_info(line: str) -> dict[str, str]:
    """Parse #EXT-X-STREAM-INF into a dict of stream properties."""
    stream_info: dict[str, str] = {}
    for part in line.replace("#EXT-X-STREAM-INF:", "").split(","):
        if "=" not in part:
            continue
        kev_value_parts = part.strip().split("=")
        stream_info[kev_value_parts[0]] = kev_value_parts[1]
    return stream_info


def _parse_hls_key(line: str, current_key: str | None) -> str | None:
    """Parse #EXT-X-KEY and return the key URI, or None for METHOD=NONE."""
    if "METHOD=NONE" in line:
        return None
    if ",URI=" in line:
        return line.split(",URI=")[1].strip('"')
    return current_key


def _parse_extma_line(line: str) -> dict[str, str]:
    """Parse #EXTMA into a metadata dict (double-pipe-separated key=value pairs)."""
    raw = line.split("#EXTMA:", 1)[1]
    metadata: dict[str, str] = {}
    for pair in raw.split(FIELD_SEPARATOR):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        metadata[k.strip()] = v.strip()
    return metadata


def _parse_extprov_line(line: str) -> ProviderMappingInfo | None:
    """Parse #EXTPROV (double-pipe-separated, 2 required + 5 optional fields)."""
    parts = line.split("#EXTPROV:", 1)[1].strip().split(FIELD_SEPARATOR)
    if len(parts) < 2 or len(parts) > 7:
        return None
    try:
        return ProviderMappingInfo(
            domain=parts[0],
            item_id=parts[1],
            instance_id=parts[2] if len(parts) > 2 else "",
            content_type=parts[3] if len(parts) > 3 else "",
            # older versions wrote a 44.1 kHz Qobuz rate as 44100.0
            sample_rate=int(float(parts[4])) if len(parts) > 4 and parts[4] else 0,
            bit_depth=int(parts[5]) if len(parts) > 5 and parts[5] else 0,
            bit_rate=int(parts[6]) if len(parts) > 6 and parts[6] else 0,
        )
    except ValueError:
        return None


def _parse_extimg_line(line: str) -> ImageInfo | None:
    """Parse #EXTIMG (double-pipe-separated, expects 4 fields)."""
    parts = line.split("#EXTIMG:", 1)[1].strip().split(FIELD_SEPARATOR)
    if len(parts) != 4:
        return None
    return ImageInfo(
        type=parts[0],
        path=parts[1],
        provider=parts[2],
        remotely_accessible=parts[3].lower() == "true",
    )


def _parse_extartist_line(line: str) -> ArtistInfo | None:
    """Parse #EXTARTIST (double-pipe-separated, expects 4 fields)."""
    parts = line.split("#EXTARTIST:", 1)[1].strip().split(FIELD_SEPARATOR)
    if len(parts) != 4 or not parts[0]:
        return None
    return ArtistInfo(
        name=parts[0],
        provider_domain=parts[1],
        item_id=parts[2],
        provider_instance=parts[3],
    )


def _parse_extalbum_line(line: str) -> AlbumInfo | None:
    """Parse #EXTALBUM (double-pipe-separated, expects 5 fields)."""
    parts = line.split("#EXTALBUM:", 1)[1].strip().split(FIELD_SEPARATOR)
    if len(parts) != 5 or not parts[0]:
        return None
    return AlbumInfo(
        name=parts[0],
        provider_domain=parts[1],
        item_id=parts[2],
        provider_instance=parts[3],
        version=parts[4],
    )


def _parse_extpodcast_line(line: str) -> PodcastInfo | None:
    """Parse #EXTPODCAST (double-pipe-separated, expects 4 fields)."""
    parts = line.split("#EXTPODCAST:", 1)[1].strip().split(FIELD_SEPARATOR)
    if len(parts) != 4 or not parts[0]:
        return None
    return PodcastInfo(
        name=parts[0],
        provider_domain=parts[1],
        item_id=parts[2],
        provider_instance=parts[3],
    )
