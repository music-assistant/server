"""Several helper/utils to compare objects."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from difflib import SequenceMatcher
from enum import Enum, IntEnum
from functools import lru_cache
from typing import Final

from music_assistant_models.enums import ExternalID, MediaType, PlaylistMatchPolicy
from music_assistant_models.helpers import create_safe_string
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    ItemMapping,
    MediaItem,
    MediaItemMetadata,
    MediaItemType,
    Playlist,
    Podcast,
    Radio,
    Track,
)

from music_assistant.helpers.external_ids import is_valid_isrc, normalize_external_id
from music_assistant.helpers.util import extract_title_artist_credits, parse_title_and_version

# external ids that identify an artist, strongest first
ARTIST_EXTERNAL_ID_TYPES: Final = (ExternalID.MB_ARTIST, ExternalID.DISCOGS, ExternalID.TADB)

IGNORE_VERSIONS = (
    "explicit",  # explicit is matched separately
    "music from and inspired by the motion picture",
    "original soundtrack",
    "hi-res",  # quality is handled separately
)

_VERSION_IGNORE_WORDS = {
    "album",
    "at",
    "edition",
    "variant",
    "versie",
    "version",
    "versione",
}
_VERSION_WORD_ALIASES = {
    "remastered": "remaster",
}
# phrases stripped from a version before tokenizing: they may contain punctuation
# ("hi-res") that the tokenizer would otherwise split into meaningful-looking tokens
_IGNORE_VERSION_PATTERNS = tuple(
    re.compile(rf"\b{re.escape(phrase)}\b", re.IGNORECASE) for phrase in IGNORE_VERSIONS
)

# version tokens that signal a fundamentally different recording (not just packaging),
# so they must never be treated as an ambiguous/mergeable edition difference
_RECORDING_CONFLICT_VERSION_TOKENS = {
    "acoustic",
    "atmos",
    "cover",
    "demo",
    "instrumental",
    "karaoke",
    "live",
    "remix",
    "session",
}
_FEATURED_ARTIST_SPLITTER = re.compile(
    r"\s*(?:,|&|\+|\band\b|\bwith\b)\s*",
    re.IGNORECASE,
)
# Split structured artist lists conservatively; '&' and 'with' often belong to band names.
_ARTIST_LIST_SPLITTER = re.compile(r"\s*,\s*")
_SPACED_AND = re.compile(r"\sand\s", re.IGNORECASE)
# How a station joins the artists of one credit into a single name, where a provider lists
# them separately ("FISHER & LAUREL", "Calvin Harris feat. Rihanna"). Only a credited string
# is split this way: a provider's artist name may hold '&' or 'with' as part of a band name,
# so a structured artist is split on commas only (see _ARTIST_LIST_SPLITTER).
_CREDIT_ARTIST_SPLITTER = re.compile(
    r"\s*(?:,|&|\+|\band\b|\bwith\b|\bfeat(?:uring)?\b\.?|\bft\b\.?)\s*",
    re.IGNORECASE,
)

# retail suffixes a provider (notably Apple Music) appends to an EP/single title.
# Entries must be a single ASCII alphanumeric word: album_retail_suffix_sql_match matches
# on the normalized key, so anything else stops covering what the pattern below matches.
_ALBUM_RETAIL_SUFFIXES: Final = ("EP", "Single")
# escaped, so an entry that happens to contain regex syntax stays a literal alternative
_ALBUM_SUFFIX_ALTERNATION: Final = "|".join(re.escape(suffix) for suffix in _ALBUM_RETAIL_SUFFIXES)
# the trailing retail suffix as it appears in a raw album title: set off by a dash
# (any style, and only the space in front of it counts, so "K-EP" keeps its name) or
# wrapped in brackets, which need no space to be unambiguous. A bare trailing word is
# deliberately not accepted, as it is just as likely part of the title itself,
# as in "The SL2 EP" or "Saturday Night Single"
_ALBUM_SUFFIX_PATTERN = re.compile(
    rf"\s+[-\u2013\u2014]\s*(?P<suffix>{_ALBUM_SUFFIX_ALTERNATION})\s*$"
    rf"|\s*[(\[](?P<bracketed>{_ALBUM_SUFFIX_ALTERNATION})[)\]]\s*$",
    re.IGNORECASE,
)
# normalizing a title drops the separator, so the suffix survives as a plain trailing
# fragment of the name key ("Foo - EP" -> "fooep"): appending one of these to a key
# yields the key the same album is stored under when a provider spells out the suffix.
# create_safe_string reduces each key to lowercase ASCII alphanumerics, which is what
# lets the query builders interpolate them into SQL directly.
ALBUM_RETAIL_SUFFIX_KEYS: Final = tuple(
    create_safe_string(suffix, True, True) for suffix in _ALBUM_RETAIL_SUFFIXES
)

# duration tolerances (seconds) for track comparisons: an external-id corroborated
# match allows more duration drift than a bare title/version fallback
_ISRC_DURATION_TOLERANCE = 8
_FALLBACK_DURATION_TOLERANCE = 2
_TRACK_DURATION_TOLERANCE = 3
_LOOSE_TRACK_DURATION_TOLERANCE = 5

# library matching option, set by the music controller from its config: a remaster shares
# its MusicBrainz recording id with the original, so only its version can keep the two apart
_keep_remasters_apart = False


class AlbumMatchEvidence(Enum):
    """Confidence level for an album identity comparison."""

    MATCH = "match"
    NO_MATCH = "no_match"
    INSUFFICIENT = "insufficient"


class TrackMatchConfidence(IntEnum):
    """Confidence level for a cross-provider track match."""

    NO_MATCH = 0
    LOOSE = 1
    LIKELY = 2
    EXACT = 3


# EXACT needs release-level evidence; looser policies accept recording-level matches.
_MATCH_POLICY_MINIMUM_CONFIDENCE: Final[dict[PlaylistMatchPolicy, TrackMatchConfidence]] = {
    PlaylistMatchPolicy.EXACT: TrackMatchConfidence.EXACT,
    PlaylistMatchPolicy.SAME_RECORDING: TrackMatchConfidence.LIKELY,
    PlaylistMatchPolicy.BEST_EFFORT: TrackMatchConfidence.LOOSE,
}


def match_policy_minimum_confidence(match_policy: PlaylistMatchPolicy) -> TrackMatchConfidence:
    """Return the minimum track-match confidence accepted by a match policy."""
    return _MATCH_POLICY_MINIMUM_CONFIDENCE[match_policy]


def set_keep_remasters_apart(enabled: bool) -> None:
    """Set whether matching keeps a remaster apart from the original and other remasters."""
    global _keep_remasters_apart  # noqa: PLW0603
    _keep_remasters_apart = enabled


def get_keep_remasters_apart() -> bool:
    """Return whether matching keeps a remaster apart from the original and other remasters."""
    return _keep_remasters_apart


def compare_media_item(
    base_item: MediaItemType | ItemMapping,
    compare_item: MediaItemType | ItemMapping,
    strict: bool = True,
) -> bool | None:
    """Compare two media items and return True if they match."""
    if base_item.media_type == MediaType.ARTIST and compare_item.media_type == MediaType.ARTIST:
        assert isinstance(base_item, Artist | ItemMapping)  # for type checking
        assert isinstance(compare_item, Artist | ItemMapping)  # for type checking
        return compare_artist(base_item, compare_item, strict)
    if base_item.media_type == MediaType.ALBUM and compare_item.media_type == MediaType.ALBUM:
        assert isinstance(base_item, Album | ItemMapping)  # for type checking
        assert isinstance(compare_item, Album | ItemMapping)  # for type checking
        return compare_album(base_item, compare_item, strict)
    if base_item.media_type == MediaType.TRACK and compare_item.media_type == MediaType.TRACK:
        assert isinstance(base_item, Track)  # for type checking
        assert isinstance(compare_item, Track)  # for type checking
        return compare_track(base_item, compare_item, strict)
    if base_item.media_type == MediaType.PLAYLIST and compare_item.media_type == MediaType.PLAYLIST:
        assert isinstance(base_item, Playlist | ItemMapping)  # for type checking
        assert isinstance(compare_item, Playlist | ItemMapping)  # for type checking
        return compare_playlist(base_item, compare_item, strict)
    if base_item.media_type == MediaType.RADIO and compare_item.media_type == MediaType.RADIO:
        assert isinstance(base_item, Radio | ItemMapping)  # for type checking
        assert isinstance(compare_item, Radio | ItemMapping)  # for type checking
        return compare_radio(base_item, compare_item, strict)
    if (
        base_item.media_type == MediaType.AUDIOBOOK
        and compare_item.media_type == MediaType.AUDIOBOOK
    ):
        assert isinstance(base_item, Audiobook | ItemMapping)  # for type checking
        assert isinstance(compare_item, Audiobook | ItemMapping)  # for type checking
        return compare_audiobook(base_item, compare_item, strict)
    if base_item.media_type == MediaType.PODCAST and compare_item.media_type == MediaType.PODCAST:
        assert isinstance(base_item, Podcast | ItemMapping)  # for type checking
        assert isinstance(compare_item, Podcast | ItemMapping)  # for type checking
        return compare_podcast(base_item, compare_item, strict)
    assert isinstance(base_item, ItemMapping)  # for type checking
    assert isinstance(compare_item, ItemMapping)  # for type checking
    return compare_item_mapping(base_item, compare_item, strict)


def compare_artist(
    base_item: Artist | ItemMapping,
    compare_item: Artist | ItemMapping,
    strict: bool = True,
) -> bool | None:
    """Compare two artist items and return True if they match."""
    # return early on exact item_id match
    if compare_item_ids(base_item, compare_item):
        return True
    # return early on (un)matched external id
    for ext_id in ARTIST_EXTERNAL_ID_TYPES:
        external_id_match = compare_external_ids(
            base_item.external_ids, compare_item.external_ids, ext_id
        )
        if external_id_match is not None:
            return external_id_match
    # return early if artist_types don't match
    if (
        isinstance(base_item, Artist)
        and isinstance(compare_item, Artist)
        and base_item.artist_type != compare_item.artist_type
    ):
        return False
    # finally comparing on (exact) name match
    return compare_strings(
        _without_leading_the(base_item.name), _without_leading_the(compare_item.name), strict=strict
    )


def compare_album(
    base_item: Album | ItemMapping,
    compare_item: Album | ItemMapping,
    strict: bool = True,
) -> bool | None:
    """Compare two album items and return True if they match."""
    return compare_album_evidence(base_item, compare_item, strict) == AlbumMatchEvidence.MATCH


def compare_album_evidence(
    base_item: Album | ItemMapping,
    compare_item: Album | ItemMapping,
    strict: bool = True,
    base_tracks: Sequence[Track] | None = None,
    compare_tracks: Sequence[Track] | None = None,
) -> AlbumMatchEvidence:
    """
    Return the match evidence for two album items.

    Unlike `compare_album`, this distinguishes a confident non-match from
    insufficient metadata (e.g. an edition difference that cannot be resolved from
    the album's own fields), so a caller that can fetch tracklists knows when doing
    so may still resolve the comparison. If `base_tracks`/`compare_tracks` are
    supplied, an ordered track fingerprint comparison is used to resolve that
    remaining ambiguity, and a conflicting fingerprint overrides an otherwise
    nominally-matching album (e.g. identical title/version/year but a different
    number of tracks).

    :param base_tracks: Ordered tracklist for base_item, if already available to the caller.
    :param compare_tracks: Ordered tracklist for compare_item, if already available.
    """
    # return early on exact item_id match
    if compare_item_ids(base_item, compare_item):
        return AlbumMatchEvidence.MATCH

    # return early on (un)matched authoritative external id
    external_id_evidence = _compare_album_external_ids(base_item, compare_item)
    if external_id_evidence is not None:
        return external_id_evidence

    return _compare_album_metadata(base_item, compare_item, strict, base_tracks, compare_tracks)


def _compare_album_external_ids(
    base_item: Album | ItemMapping, compare_item: Album | ItemMapping
) -> AlbumMatchEvidence | None:
    """Return decisive match evidence from an authoritative external id, if either has one."""
    for ext_id in (
        ExternalID.MB_ALBUM,
        ExternalID.DISCOGS,
        ExternalID.TADB,
    ):
        external_id_match = compare_external_ids(
            base_item.external_ids, compare_item.external_ids, ext_id
        )
        if external_id_match is not None:
            return AlbumMatchEvidence.MATCH if external_id_match else AlbumMatchEvidence.NO_MATCH
    return None


def _compare_album_metadata(
    base_item: Album | ItemMapping,
    compare_item: Album | ItemMapping,
    strict: bool,
    base_tracks: Sequence[Track] | None,
    compare_tracks: Sequence[Track] | None,
) -> AlbumMatchEvidence:
    """Return match evidence from the albums' own metadata, without any identity checks."""
    # barcode/ASIN are shared across pressings and are non-unique corroboration only,
    # so they are never used on their own, only to resolve a year, edition or album
    # artist difference below
    secondary_external_id_match = any(
        compare_external_ids(base_item.external_ids, compare_item.external_ids, ext_id) is True
        for ext_id in (ExternalID.ASIN, ExternalID.BARCODE)
    )

    # a real edition conflict (e.g. deluxe vs. live) is decisive, an ambiguous
    # subset/superset wording (e.g. "2022 Remaster" vs "Deluxe 2022 Remaster") is not
    version_evidence = _compare_album_version(base_item.version, compare_item.version)
    if version_evidence == AlbumMatchEvidence.NO_MATCH:
        return AlbumMatchEvidence.NO_MATCH
    # compare name
    if not compare_album_name(base_item.name, compare_item.name):
        return AlbumMatchEvidence.NO_MATCH

    ambiguous = version_evidence == AlbumMatchEvidence.INSUFFICIENT
    if ambiguous and secondary_external_id_match:
        # a shared barcode/ASIN identifies the same retail product, which resolves an
        # ambiguous edition wording; when the caller supplies tracklists, a conflicting
        # fingerprint still overrides
        ambiguous = False
    if not strict and (isinstance(base_item, ItemMapping) or isinstance(compare_item, ItemMapping)):
        return _finalize_album_evidence(ambiguous, base_tracks, compare_tracks)
    # for strict matching we REQUIRE both items to be a real album object
    assert isinstance(base_item, Album)
    assert isinstance(compare_item, Album)
    # compare year: without corroboration this is provider drift, not proof either way
    if (
        base_item.year
        and compare_item.year
        and base_item.year != compare_item.year
        and not secondary_external_id_match
    ):
        ambiguous = True
    # compare explicitness
    if compare_explicit(base_item.metadata, compare_item.metadata) is False:
        return AlbumMatchEvidence.NO_MATCH
    # compare album artist(s)
    # providers list different performers for the same retail product,
    # so a shared barcode/ASIN needs just one shared artist
    # a loose compare takes an album stored without artists as unknown, not as a conflict
    if (strict or (base_item.artists and compare_item.artists)) and not compare_artists(
        base_item.artists, compare_item.artists, not strict or secondary_external_id_match
    ):
        return AlbumMatchEvidence.NO_MATCH
    return _finalize_album_evidence(ambiguous, base_tracks, compare_tracks)


def compare_album_track_fingerprint(
    base_tracks: Sequence[Track] | None,
    compare_tracks: Sequence[Track] | None,
) -> AlbumMatchEvidence:
    """
    Compare two album tracklists position-by-position and return match evidence.

    Requires an identical disc/track shape to consider two tracklists the same
    edition; a tracklist that never reports a disc number is treated as insufficient
    (not assumed disc 1) when compared against a genuinely multi-disc tracklist. At
    each position, a shared (normalized) ISRC with a compatible duration is preferred
    as identity evidence; conflicting ISRCs indicate a different recording/remaster.
    Positions without a usable ISRC on either side fall back to a normalized
    title/version match with a tight duration tolerance.

    :param base_tracks: Ordered tracklist for the base album.
    :param compare_tracks: Ordered tracklist for the album being compared.
    """
    if not base_tracks or not compare_tracks:
        return AlbumMatchEvidence.INSUFFICIENT
    base_positions = _track_positions(base_tracks)
    compare_positions = _track_positions(compare_tracks)
    if not base_positions or not compare_positions:
        return AlbumMatchEvidence.INSUFFICIENT
    base_is_multi_disc = any(disc_number > 1 for disc_number, _ in base_positions)
    compare_is_multi_disc = any(disc_number > 1 for disc_number, _ in compare_positions)
    if (base_is_multi_disc and _has_unknown_disc_layout(compare_tracks)) or (
        compare_is_multi_disc and _has_unknown_disc_layout(base_tracks)
    ):
        # one side never reports a disc number while the other is genuinely multi-disc:
        # assuming disc 1 for the unknown side would produce a false shape conflict
        return AlbumMatchEvidence.INSUFFICIENT
    if base_positions.keys() != compare_positions.keys():
        # different disc/track shape (e.g. a bonus disc or missing tracks): different edition
        return AlbumMatchEvidence.NO_MATCH

    evidence = AlbumMatchEvidence.MATCH
    for position, base_track in base_positions.items():
        position_evidence = _compare_track_fingerprint(base_track, compare_positions[position])
        if position_evidence == AlbumMatchEvidence.NO_MATCH:
            return AlbumMatchEvidence.NO_MATCH
        if position_evidence == AlbumMatchEvidence.INSUFFICIENT:
            evidence = AlbumMatchEvidence.INSUFFICIENT
    return evidence


def album_tracks_have_positions(tracks: Sequence[Track] | None) -> bool:
    """
    Return True if a tracklist has a trustworthy, unambiguous disc/track layout.

    A caller choosing a base tracklist for album-track fingerprinting can use this to
    reject a tracklist whose positions cannot be trusted (a missing disc or track number,
    or a duplicate position) and fall back to another source instead.

    :param tracks: Tracklist to inspect.
    """
    if not tracks:
        return False
    # a missing disc or track number is treated as unknown rather than silently assumed,
    # so such a tracklist is not trusted as a shape reference
    if any(not track.disc_number or not track.track_number for track in tracks):
        return False
    return bool(_track_positions(tracks))


def compare_track(
    base_item: Track,
    compare_item: Track,
    strict: bool = True,
    track_albums: list[Album] | None = None,
    *,
    match_remasters: bool = False,
) -> bool:
    """
    Compare two track items and return True if they match.

    :param match_remasters: Ignore the option that keeps remastered versions apart.
    """
    # return early on exact item_id match
    if compare_item_ids(base_item, compare_item):
        return True
    # tracks on the same album but different discs are always distinct,
    # even if they share external IDs (e.g. same recording on multiple discs)
    if (
        base_item.album
        and compare_item.album
        and base_item.disc_number
        and compare_item.disc_number
        and base_item.disc_number != compare_item.disc_number
        and compare_album(base_item.album, compare_item.album, False)
    ):
        return False
    # a remaster shares the original's recording id, so its version is checked first; a loose
    # compare (e.g. one corroborating an artist) still takes it for the same recording
    if (
        strict
        and not match_remasters
        and _remasters_kept_apart(base_item, compare_item, base_item.album, compare_item.album)
    ):
        return False
    # return early on (un)matched primary/unique external id
    for ext_id in (
        ExternalID.MB_RECORDING,
        ExternalID.MB_TRACK,
        ExternalID.ACOUSTID,
    ):
        external_id_match = compare_external_ids(
            base_item.external_ids, compare_item.external_ids, ext_id
        )
        if external_id_match is not None:
            return external_id_match
    # check secondary external id matches
    for ext_id in (
        ExternalID.DISCOGS,
        ExternalID.TADB,
        ExternalID.ISRC,
        ExternalID.ASIN,
    ):
        external_id_match = compare_external_ids(
            base_item.external_ids, compare_item.external_ids, ext_id
        )
        if external_id_match is True:
            # we got a 'soft-match' on a secondary external id (like ISRC)
            # but we do a double check on duration
            if abs(base_item.duration - compare_item.duration) <= _ISRC_DURATION_TOLERANCE:
                return True

    # compare name
    if not compare_strings(base_item.name, compare_item.name, strict=True):
        return False
    # track artist(s) must match
    if not compare_artists(base_item.artists, compare_item.artists, any_match=not strict):
        return False
    # track version must match
    if strict and not compare_version(base_item.version, compare_item.version):
        return False
    # check if both tracks are (not) explicit
    if base_item.metadata.explicit is None and isinstance(base_item.album, Album):
        base_item.metadata.explicit = base_item.album.metadata.explicit
    if compare_item.metadata.explicit is None and isinstance(compare_item.album, Album):
        compare_item.metadata.explicit = compare_item.album.metadata.explicit
    if strict and compare_explicit(base_item.metadata, compare_item.metadata) is False:
        return False

    # exact albumtrack match = 100% match
    # a missing disc number means unknown: assume disc 1 (local files often omit the tag)
    if (
        base_item.album
        and compare_item.album
        and compare_album(base_item.album, compare_item.album, False)
        and base_item.track_number
        and compare_item.track_number
        and (base_item.disc_number or 1) == (compare_item.disc_number or 1)
        and base_item.track_number == compare_item.track_number
    ):
        return True

    # fallback: exact album match and (near-exact) track duration match
    if (
        base_item.album is not None
        and compare_item.album is not None
        and (base_item.track_number == 0 or compare_item.track_number == 0)
        and compare_album(base_item.album, compare_item.album, False)
        and abs(base_item.duration - compare_item.duration) <= 3
    ):
        return True

    # fallback: additional compare albums provided for base track
    if (
        compare_item.album is not None
        and track_albums
        and abs(base_item.duration - compare_item.duration) <= 3
    ):
        for track_album in track_albums:
            if compare_album(track_album, compare_item.album, False):
                return True

    # fallback edge case: albumless track with the same duration, to the second
    if (
        base_item.album is None
        and compare_item.album is None
        and base_item.disc_number == 0
        and compare_item.disc_number == 0
        and base_item.track_number == 0
        and compare_item.track_number == 0
        and abs(base_item.duration - compare_item.duration) < 1
    ):
        return True

    if strict:
        # in strict mode, we require an exact album match so return False here
        return False

    # Accept last resort (in non strict mode): (near) exact duration,
    # otherwise fail all other cases.
    # Note that as this stage, all other info already matches,
    # such as title, artist etc.
    return abs(base_item.duration - compare_item.duration) <= 2


def _same_instance_item_match(
    base_item: MediaItem | ItemMapping, compare_item: MediaItem | ItemMapping
) -> bool:
    """
    Return whether two items share the same provider instance and item id.

    Unlike ``compare_item_ids``, this does not widen across sibling instances.
    """
    if not base_item.provider or not compare_item.provider:
        return False
    if not base_item.item_id or not compare_item.item_id:
        return False
    if base_item.provider == compare_item.provider and base_item.item_id == compare_item.item_id:
        return True
    base_mappings = getattr(base_item, "provider_mappings", None)
    if base_mappings is not None:
        for prov_l in base_mappings:
            if prov_l.provider_instance == compare_item.provider and prov_l.item_id == (
                compare_item.item_id
            ):
                return True
    compare_mappings = getattr(compare_item, "provider_mappings", None)
    if compare_mappings is not None:
        for prov_r in compare_mappings:
            if prov_r.provider_instance == base_item.provider and prov_r.item_id == (
                base_item.item_id
            ):
                return True
    return False


def _same_album(
    base_album: Album | ItemMapping | None,
    compare_album_item: Album | ItemMapping | None,
) -> bool:
    """
    Return whether two album references used as track evidence are the same album.

    Unlike ``compare_album(strict=False)``, this does not widen across sibling
    instances of non-streaming domains.
    """
    if base_album is None or compare_album_item is None:
        return False
    if _same_instance_item_match(base_album, compare_album_item):
        return True
    external_id_evidence = _compare_album_external_ids(base_album, compare_album_item)
    if external_id_evidence is not None:
        return external_id_evidence == AlbumMatchEvidence.MATCH
    return (
        _compare_album_metadata(base_album, compare_album_item, False, None, None)
        == AlbumMatchEvidence.MATCH
    )


def _album_has_authoritative_release_evidence(
    base_album: Album | ItemMapping | None, compare_album_item: Album | ItemMapping | None
) -> bool:
    """
    Return whether two album references share decisive, release-level evidence.

    Barcode and ASIN matches do not qualify on their own.
    """
    if base_album is None or compare_album_item is None:
        return False
    if _same_instance_item_match(base_album, compare_album_item):
        return True
    return any(
        compare_external_ids(base_album.external_ids, compare_album_item.external_ids, ext_id)
        is True
        for ext_id in (ExternalID.MB_ALBUM, ExternalID.DISCOGS, ExternalID.TADB)
    )


def compare_track_evidence(
    base_item: Track,
    compare_item: Track,
    base_album: Album | ItemMapping | None = None,
    compare_album_item: Album | ItemMapping | None = None,
    *,
    allow_item_id_match: bool = True,
) -> TrackMatchConfidence:
    """
    Return the confidence that two provider tracks represent the same recording.

    :param base_item: Reference track.
    :param compare_item: Candidate track.
    :param base_album: Optional full album for the reference track.
    :param compare_album_item: Optional full album for the candidate track.
    :param allow_item_id_match: Trust shared provider item identity as exact evidence.
    """
    if allow_item_id_match and _same_instance_item_match(base_item, compare_item):
        return TrackMatchConfidence.EXACT

    base_album = base_album or base_item.album
    compare_album_item = compare_album_item or compare_item.album
    mb_track_match = compare_external_ids(
        base_item.external_ids, compare_item.external_ids, ExternalID.MB_TRACK
    )
    recording_id_match = False
    for external_id_type in (ExternalID.MB_RECORDING, ExternalID.ACOUSTID):
        external_id_match = compare_external_ids(
            base_item.external_ids, compare_item.external_ids, external_id_type
        )
        if external_id_match is False:
            return TrackMatchConfidence.NO_MATCH
        recording_id_match |= external_id_match is True
    if mb_track_match is True:
        return TrackMatchConfidence.EXACT

    base_version = _track_version(base_item)
    compare_version_value = _track_version(compare_item)
    if _track_versions_conflict(base_version, compare_version_value) or _remasters_kept_apart(
        base_item, compare_item, base_album, compare_album_item
    ):
        return TrackMatchConfidence.NO_MATCH
    base_explicit = _track_explicit(base_item, base_album)
    compare_explicit_value = _track_explicit(compare_item, compare_album_item)
    if (
        base_explicit is not None
        and compare_explicit_value is not None
        and base_explicit != compare_explicit_value
    ):
        return TrackMatchConfidence.NO_MATCH

    title_matches = compare_track_title(base_item.name, compare_item.name)
    artists_match = _track_artist_credits_match(base_item, compare_item)
    versions_match = compare_version(base_version, compare_version_value)
    same_album = (
        isinstance(base_album, Album)
        and isinstance(compare_album_item, Album)
        and _same_album(base_album, compare_album_item)
    )
    if (
        mb_track_match is not False
        and same_album
        and title_matches
        and artists_match
        and versions_match
        and _same_album_position_matches(base_item, compare_item)
    ):
        # Matching metadata on the same album is only EXACT with release-level evidence.
        return (
            TrackMatchConfidence.EXACT
            if _album_has_authoritative_release_evidence(base_album, compare_album_item)
            else TrackMatchConfidence.LIKELY
        )

    if recording_id_match:
        return TrackMatchConfidence.LIKELY

    base_isrcs = _track_isrcs(base_item)
    compare_isrcs = _track_isrcs(compare_item)
    if base_isrcs.intersection(compare_isrcs) and _track_durations_match(
        base_item, compare_item, _ISRC_DURATION_TOLERANCE
    ):
        return TrackMatchConfidence.LIKELY

    if _same_album_position_conflicts(
        base_item,
        compare_item,
        base_album,
        compare_album_item,
    ):
        return TrackMatchConfidence.NO_MATCH
    if not title_matches or not artists_match:
        return TrackMatchConfidence.NO_MATCH
    if versions_match and _track_durations_match(
        base_item, compare_item, _TRACK_DURATION_TOLERANCE
    ):
        return TrackMatchConfidence.LIKELY
    if (
        _is_missing_remaster_version(base_version, compare_version_value)
        and _album_years_match(base_album, compare_album_item)
        and _track_durations_match(base_item, compare_item, _TRACK_DURATION_TOLERANCE)
    ):
        return TrackMatchConfidence.LIKELY
    if _track_durations_match(base_item, compare_item, _LOOSE_TRACK_DURATION_TOLERANCE):
        return TrackMatchConfidence.LOOSE
    if not _track_durations_conflict(base_item, compare_item, _LOOSE_TRACK_DURATION_TOLERANCE):
        # Unknown duration on one side is not evidence against the match.
        return TrackMatchConfidence.LOOSE
    return TrackMatchConfidence.NO_MATCH


def compare_track_title(base_title: str, compare_title: str) -> bool:
    """Return whether two track titles have the same identity."""
    if compare_strings(base_title, compare_title, strict=True):
        return True
    base_search_title, _ = parse_title_and_version(base_title, strip_for_search=True)
    compare_search_title, _ = parse_title_and_version(compare_title, strip_for_search=True)
    return compare_strings(base_search_title, compare_search_title, strict=True)


def tracks_share_title_or_artist(base_item: Track, compare_item: Track) -> bool:
    """
    Return True if two tracks share their title or the name of one of their artists.

    Case, punctuation, a version in the title and a small typo are ignored.
    """
    base_title, _ = parse_title_and_version(base_item.name, strip_for_search=True)
    compare_title, _ = parse_title_and_version(compare_item.name, strip_for_search=True)
    if _names_alike(base_title, compare_title):
        return True
    return any(
        _names_alike(base_artist.name, other_artist.name)
        for base_artist in base_item.artists
        for other_artist in compare_item.artists
    )


def match_ranked_tracks(
    ranking: Iterable[tuple[str, str]], tracks: Sequence[Track]
) -> Iterator[Track | None]:
    """
    Yield the track each entry of a ranking names, in the order of the ranking.

    An entry names a track by its MusicBrainz recording id, else by its title: an exact title
    before a similar one, the original recording before a live, remix or other version of it.
    Each track is yielded for one entry at most; None for an entry that names none of them.

    :param ranking: The entries, each a title and a MusicBrainz recording id (empty if unknown).
    :param tracks: The tracks to find the entries among.
    """
    by_mbid = {
        value: track
        for track in tracks
        for id_type, value in track.external_ids
        if id_type == ExternalID.MB_RECORDING
    }
    listed: set[str] = set()
    for title, mbid in ranking:
        track = by_mbid.get(mbid)
        if track is None or track.item_id in listed:
            unlisted = [candidate for candidate in tracks if candidate.item_id not in listed]
            # an exact title before a similar one: "Revolution" is not "Revolution 1"
            named = [
                candidate for candidate in unlisted if compare_strings(candidate.name, title, True)
            ] or [
                candidate for candidate in unlisted if compare_strings(candidate.name, title, False)
            ]
            if not named:
                yield None
                continue
            # the original recording before a live, remix or other version of it
            track = min(named, key=lambda candidate: bool(candidate.version))
        listed.add(track.item_id)
        yield track


def track_durations_agree(base_track: Track, compare_track: Track) -> bool:
    """Return whether two tracks may be one recording by duration, an unknown duration passing."""
    return not _track_durations_conflict(base_track, compare_track, _ISRC_DURATION_TOLERANCE)


def track_versions_conflict(base_track: Track, compare_track: Track) -> bool:
    """Return whether the versions of two tracks name different recordings, such as a live take."""
    return _track_versions_conflict(_track_version(base_track), _track_version(compare_track))


def compare_playlist(
    base_item: Playlist | ItemMapping,
    compare_item: Playlist | ItemMapping,
    strict: bool = True,
) -> bool | None:
    """Compare two Playlist items and return True if they match."""
    # require (exact) name match
    if not compare_strings(base_item.name, compare_item.name, strict=strict):
        return False
    # require exact owner match (if not ItemMapping)
    if isinstance(base_item, Playlist) and isinstance(compare_item, Playlist):
        if not compare_strings(base_item.owner, compare_item.owner):
            return False
    # a playlist is always unique - so do a strict compare on item id(s)
    return compare_item_ids(base_item, compare_item)


def compare_radio(
    base_item: Radio | ItemMapping,
    compare_item: Radio | ItemMapping,
    strict: bool = True,
) -> bool | None:
    """Compare two Radio items and return True if they match."""
    # return early on exact item_id match
    if compare_item_ids(base_item, compare_item):
        return True
    # a tracklisted station (dynamic or finite) is its provider's own, so a same-named
    # station is a different one
    if _is_tracklisted_radio(base_item) or _is_tracklisted_radio(compare_item):
        return False
    # compare version
    if not compare_version(base_item.version, compare_item.version):
        return False
    # finally comparing on (exact) name match
    return compare_strings(base_item.name, compare_item.name, strict=strict)


def compare_audiobook(
    base_item: Audiobook | ItemMapping,
    compare_item: Audiobook | ItemMapping,
    strict: bool = True,
) -> bool | None:
    """Compare two Audiobook items and return True if they match."""
    # return early on exact item_id match
    if compare_item_ids(base_item, compare_item):
        return True

    # return early on (un)matched external id
    for ext_id in (
        ExternalID.ASIN,
        ExternalID.BARCODE,
    ):
        external_id_match = compare_external_ids(
            base_item.external_ids, compare_item.external_ids, ext_id
        )
        if external_id_match is not None:
            return external_id_match

    # compare version
    if not compare_version(base_item.version, compare_item.version):
        return False
    # compare name
    if not compare_strings(base_item.name, compare_item.name, strict=True):
        return False
    if not strict and (isinstance(base_item, ItemMapping) or isinstance(compare_item, ItemMapping)):
        return True
    # for strict matching we REQUIRE both items to be a real Audiobook object
    assert isinstance(base_item, Audiobook)
    assert isinstance(compare_item, Audiobook)
    # compare publisher
    if (
        base_item.publisher
        and compare_item.publisher
        and not compare_strings(base_item.publisher, compare_item.publisher, strict=True)
    ):
        return False

    def _audiobook_artist_name(value: str | Artist | ItemMapping) -> str:
        return value.name if isinstance(value, Artist | ItemMapping) else value

    # compare narrator(s) — different narrators indicate different recordings and must not be merged
    if base_item.narrators and compare_item.narrators:
        base_narrators = {
            create_safe_string(_audiobook_artist_name(n)) for n in base_item.narrators
        }
        compare_narrators = {
            create_safe_string(_audiobook_artist_name(n)) for n in compare_item.narrators
        }
        if base_narrators.isdisjoint(compare_narrators):
            return False
    # compare author(s)
    for author in base_item.authors:
        author_safe = create_safe_string(_audiobook_artist_name(author))
        if author_safe in [
            create_safe_string(_audiobook_artist_name(x)) for x in compare_item.authors
        ]:
            return True
    return False


def compare_podcast(
    base_item: Podcast | ItemMapping,
    compare_item: Podcast | ItemMapping,
    strict: bool = True,
) -> bool | None:
    """Compare two Podcast items and return True if they match."""
    # return early on exact item_id match
    if compare_item_ids(base_item, compare_item):
        return True

    # return early on (un)matched external id
    for ext_id in (
        ExternalID.ASIN,
        ExternalID.BARCODE,
    ):
        external_id_match = compare_external_ids(
            base_item.external_ids, compare_item.external_ids, ext_id
        )
        if external_id_match is not None:
            return external_id_match

    # compare version
    if not compare_version(base_item.version, compare_item.version):
        return False
    # compare name
    if not compare_strings(base_item.name, compare_item.name, strict=True):
        return False
    if not strict and (isinstance(base_item, ItemMapping) or isinstance(compare_item, ItemMapping)):
        return True
    # for strict matching we REQUIRE both items to be a real Podcast object
    assert isinstance(base_item, Podcast)
    assert isinstance(compare_item, Podcast)
    # compare publisher
    return not (
        base_item.publisher
        and compare_item.publisher
        and not compare_strings(base_item.publisher, compare_item.publisher, strict=True)
    )


def compare_item_mapping(
    base_item: ItemMapping,
    compare_item: ItemMapping,
    strict: bool = True,
) -> bool | None:
    """Compare two ItemMapping items and return True if they match."""
    # return early on exact item_id match
    if compare_item_ids(base_item, compare_item):
        return True
    # return early on (un)matched external id
    # check all ExternalID, as ItemMapping is a minimized obj for all MediaItems
    for ext_id in ExternalID:
        external_id_match = compare_external_ids(
            base_item.external_ids, compare_item.external_ids, ext_id
        )
        if external_id_match is not None:
            return external_id_match
    # compare version
    if not compare_version(base_item.version, compare_item.version):
        return False
    # finally comparing on (exact) name match
    return compare_strings(base_item.name, compare_item.name, strict=strict)


def compare_artists(
    base_items: list[Artist | ItemMapping],
    compare_items: list[Artist | ItemMapping],
    any_match: bool = True,
) -> bool:
    """Compare two lists of artist and return True if both lists match (exactly)."""
    if not base_items or not compare_items:
        return False
    # match if first artist matches in both lists
    if compare_artist(base_items[0], compare_items[0]):
        return True
    # compare the artist lists
    matches = 0
    for base_item in base_items:
        for compare_item in compare_items:
            if compare_artist(base_item, compare_item):
                if any_match:
                    return True
                matches += 1
    return len(base_items) == len(compare_items) == matches


def compare_item_ids(
    base_item: MediaItem | ItemMapping, compare_item: MediaItem | ItemMapping
) -> bool:
    """Compare item_id(s) of two media items."""
    if not base_item.provider or not compare_item.provider:
        return False
    if not base_item.item_id or not compare_item.item_id:
        return False
    if base_item.provider == compare_item.provider and base_item.item_id == compare_item.item_id:
        return True

    base_prov_ids = getattr(base_item, "provider_mappings", None)
    compare_prov_ids = getattr(compare_item, "provider_mappings", None)

    if base_prov_ids is not None:
        assert isinstance(base_item, MediaItem)  # for type checking
        for prov_l in base_item.provider_mappings:
            if (
                prov_l.provider_instance == compare_item.provider
                and prov_l.item_id == compare_item.item_id
            ):
                return True

    if compare_prov_ids is not None:
        assert isinstance(compare_item, MediaItem)  # for type checking
        for prov_r in compare_item.provider_mappings:
            if (
                prov_r.provider_instance == base_item.provider
                and prov_r.item_id == base_item.item_id
            ):
                return True

    if base_prov_ids is not None and compare_prov_ids is not None:
        assert isinstance(base_item, MediaItem)  # for type checking
        assert isinstance(compare_item, MediaItem)  # for type checking
        for prov_l in base_item.provider_mappings:
            for prov_r in compare_item.provider_mappings:
                if prov_l.provider_domain != prov_r.provider_domain:
                    continue
                if (
                    prov_l.is_unique or prov_r.is_unique
                ) and prov_l.provider_instance != prov_r.provider_instance:
                    continue
                if prov_l.item_id == prov_r.item_id:
                    return True
    return False


def compare_external_ids(
    external_ids_base: set[tuple[ExternalID, str]],
    external_ids_compare: set[tuple[ExternalID, str]],
    external_id_type: ExternalID,
) -> bool | None:
    """Compare external ids and return True if a match was found."""
    validate_isrc = external_id_type == ExternalID.ISRC
    base_ids = {
        normalize_external_id(external_id_type, value)
        for current_type, value in external_ids_base
        if current_type == external_id_type and (not validate_isrc or is_valid_isrc(value))
    }
    if not base_ids:
        # return early if the requested external id type is not present in the base set
        return None
    compare_ids = {
        normalize_external_id(external_id_type, value)
        for current_type, value in external_ids_compare
        if current_type == external_id_type and (not validate_isrc or is_valid_isrc(value))
    }
    if not compare_ids:
        # return early if the requested external id type is not present in the compare set
        return None
    if base_ids.intersection(compare_ids):
        return True
    if external_id_type.is_unique:
        return False
    return None


def loose_compare_strings(base: str, alt: str) -> bool:
    """Compare strings and return True even on partial match."""
    # this is used to display 'versions' of the same track/album
    # where we account for other spelling or some additional wording in the title
    if len(base) <= 3 or len(alt) <= 3:
        return compare_strings(base, alt, True)
    word_count = len(base.strip().split(" "))
    if word_count == 1 and len(base) < 10:
        return compare_strings(base, alt, False)
    base_comp = create_safe_string(base)
    alt_comp = create_safe_string(alt)
    if base_comp in alt_comp:
        return True
    return alt_comp in base_comp


def compare_strings(str1: str, str2: str, strict: bool = True) -> bool:
    """Compare strings and return True if we have an (almost) perfect match."""
    if not str1 or not str2:
        return False
    str1_lower = str1.lower()
    str2_lower = str2.lower()
    if strict:
        # fall back to the same normalization the (search_name) candidate lookup uses,
        # so an item that selection surfaces is never rejected here on formatting alone
        return str1_lower == str2_lower or _compare_safe_strings(str1, str2)
    # return early if total length mismatch
    if abs(len(str1) - len(str2)) > 4:
        return False
    # handle '&' vs 'And'
    if " & " in str1_lower and " and " in str2_lower:
        str2 = str2_lower.replace(" and ", " & ")
    elif " and " in str1_lower and " & " in str2:
        str2 = str2_lower.replace(" & ", " and ")
    if create_safe_string(str1) == create_safe_string(str2):
        return True
    # last resort: use difflib to compare strings
    required_accuracy = 0.9 if (len(str1) + len(str2)) > 18 else 0.8
    return SequenceMatcher(a=str1_lower, b=str2_lower).ratio() > required_accuracy


def compare_artist_credit(artist_name: str, artists: Sequence[Artist | ItemMapping]) -> bool:
    """
    Return whether an artist credit names the artists of a track.

    A station may credit several artists as one name ("FISHER & LAUREL",
    "Calvin Harris feat. Rihanna") where a provider lists them as separate
    artists. The first artist is the primary one: a track that lists only it
    still matches, while a track that credits several artists must name them
    all.

    :param artist_name: The artist credit, as one string.
    :param artists: The artists of the track, as a track lists them.
    """
    credited = _credit_artist_parts(artist_name)
    # a provider's artist name is one credit, so only a comma-separated list splits it:
    # 'Mumford & Sons' is one band, not 'Mumford' and 'Sons'
    named = {part for artist in artists for part in _artist_credit_list_group(artist.name)}
    if not credited or not named or credited[0] not in named:
        return False
    # a track that credits several artists must name all of them; one that lists only the
    # primary artist is not refused over a featured credit it omits
    return len(named) == 1 or set(credited) <= named


def compare_version(base_version: str, compare_version: str) -> bool:
    """Compare version string."""
    return _normalize_version_tokens(base_version) == _normalize_version_tokens(compare_version)


def compare_album_name(base_name: str, compare_name: str) -> bool:
    """Return True if two album titles are the same identity, ignoring formatting drift."""
    base_suffix = _album_retail_suffix(base_name)
    compare_suffix = _album_retail_suffix(compare_name)
    if base_suffix and compare_suffix and base_suffix != compare_suffix:
        # both titles name their format and they disagree: an EP is not the single of
        # the same name, however much of the title the two share
        return False
    return compare_strings(
        strip_album_retail_suffix(base_name), strip_album_retail_suffix(compare_name)
    )


def strip_album_retail_suffix(name: str) -> str:
    """Return an album title without its retail suffix ("Foo - EP" -> "Foo")."""
    # the suffix carries no identity information: Apple Music appends it to EP/single
    # titles while already setting album_type
    return _ALBUM_SUFFIX_PATTERN.sub("", name)


def album_retail_suffix_sql_match(name_column: str, suffix_key: str) -> str:
    """
    Return a SQL condition that holds when a raw album title spells out a retail suffix.

    :param name_column: SQL expression yielding the raw album title.
    :param suffix_key: One of :data:`ALBUM_RETAIL_SUFFIX_KEYS`.
    """
    # any non-alphanumeric in front of the word sets it off, so an ordinary title that
    # merely ends in those letters ("Step", "Singles") is left alone. Trailing brackets are
    # trimmed first, which lets one condition cover every separator a provider may use.
    # Deliberately looser than the pattern above, as this only selects the pairs the album
    # comparison is then held to
    return f"upper(rtrim({name_column}, ' )]')) GLOB '*[^A-Z0-9]{suffix_key.upper()}'"


def compare_explicit(base: MediaItemMetadata, compare: MediaItemMetadata) -> bool | None:
    """Compare if explicit is same in metadata."""
    if base.explicit is not None and compare.explicit is not None:
        # explicitness info is not always present in metadata
        # only strict compare them if both have the info set
        return base.explicit == compare.explicit
    return None


def is_explicit_album(album: Album, tracks: Iterable[Track] = ()) -> bool:
    """
    Return whether an album is known to be explicit, by its own flag or by one of its tracks.

    :param album: The album.
    :param tracks: The tracks of the album, as far as they are at hand.
    """
    # not every music service flags the album itself, so its flag alone never rules it out
    return bool(album.metadata.explicit) or any(track.metadata.explicit for track in tracks)


@lru_cache(maxsize=1024)
def _normalize_version_tokens(value: str) -> tuple[str, ...]:
    """Return meaningful, deduplicated version tokens in stable order."""
    if not value:
        return ()
    stripped_value = value.casefold()
    for pattern in _IGNORE_VERSION_PATTERNS:
        stripped_value = pattern.sub(" ", stripped_value)
    tokens = (
        _VERSION_WORD_ALIASES.get(token, token) for token in re.findall(r"[^\W_]+", stripped_value)
    )
    return tuple(sorted({token for token in tokens if token not in _VERSION_IGNORE_WORDS}))


def _album_retail_suffix(name: str) -> str:
    """Return the retail suffix an album title spells out, or an empty string."""
    match = _ALBUM_SUFFIX_PATTERN.search(name)
    if not match:
        return ""
    return (match.group("suffix") or match.group("bracketed")).casefold()


def _is_tracklisted_radio(item: Radio | ItemMapping) -> bool:
    """Return True if the item is a tracklisted (dynamic or finite) radio station."""
    return isinstance(item, Radio) and (item.is_dynamic or not item.is_endless)


def _compare_album_version(base_version: str, compare_version: str) -> AlbumMatchEvidence:
    """Return match evidence for an album version/edition comparison."""
    base_tokens = set(_normalize_version_tokens(base_version))
    compare_tokens = set(_normalize_version_tokens(compare_version))
    if base_tokens == compare_tokens:
        return AlbumMatchEvidence.MATCH
    # a recording-changing qualifier (live, karaoke, remix, ...) makes an otherwise
    # unequal pair of editions unsafe to merge, wherever it appears in either wording,
    # not only when it is the token that happens to differ between the two, and even
    # when the other side omits version metadata entirely
    if (base_tokens | compare_tokens) & _RECORDING_CONFLICT_VERSION_TOKENS:
        return AlbumMatchEvidence.NO_MATCH
    if _keep_remasters_apart and _remaster_versions_conflict(base_version, compare_version):
        # a remaster kept apart is a recording of its own, which no tracklist may overrule
        return AlbumMatchEvidence.NO_MATCH
    if not base_tokens or not compare_tokens:
        # a provider commonly omits edition metadata entirely (e.g. a remaster tagged
        # without a version string), so a blank version next to a real one is
        # undecided rather than a proven conflict: let a tracklist resolve it
        return AlbumMatchEvidence.INSUFFICIENT
    if base_tokens < compare_tokens or compare_tokens < base_tokens:
        # one version's wording is a strict subset of the other's (e.g. "2022 Remaster"
        # vs. "Deluxe 2022 Remaster"): an ambiguous packaging difference a tracklist can resolve
        return AlbumMatchEvidence.INSUFFICIENT
    return AlbumMatchEvidence.NO_MATCH


def _names_alike(base: str, compare: str) -> bool:
    """Return True if two names are equal but for case, punctuation or a small typo."""
    return compare_strings(base, compare, strict=True) or compare_strings(
        base, compare, strict=False
    )


def _compare_safe_strings(base: str, compare: str) -> bool:
    """Return True if two names are equal ignoring case, diacritics, punctuation and spacing."""
    base_safe = _normalize_name(base)
    compare_safe = _normalize_name(compare)
    if base_safe and compare_safe:
        return base_safe == compare_safe
    if base_safe or compare_safe:
        return False
    # both names collapse to nothing under normalization (e.g. the band "!!!"): fall back
    # to a raw comparison with all whitespace removed, so spacing drift ("( )" vs "()")
    # still matches while unrelated symbol-only names don't
    return "".join(base.split()).casefold() == "".join(compare.split()).casefold()


def _without_leading_the(name: str) -> str:
    """Return an artist name without a leading 'The', unless that is the whole name."""
    if name[:4].casefold() == "the " and name[4:].strip():
        return name[4:]
    return name


@lru_cache(maxsize=1024)
def _normalize_name(name: str) -> str:
    """Return a punctuation/diacritic/whitespace-insensitive name for identity checks."""
    # providers write the same name with '&' or 'and' ("Tom Petty & the Heartbreakers");
    # the safe string drops the '&', so drop a spaced 'and' too
    core = create_safe_string(_SPACED_AND.sub(" ", name), True, True)
    if not core:
        # a name made up entirely of symbols is decided on its complete raw spelling
        return core
    stripped = name.strip()
    # a symbol bordering the title belongs to it ("MOTOMAMI +"), however it is spaced,
    # while punctuation and symbols between words are drift two spellings may differ on
    return f"{_edge_symbols(stripped)}{core}{_edge_symbols(stripped[::-1])[::-1]}"


def _edge_symbols(name: str) -> str:
    """Return the run of identity-bearing symbols at the start of a title."""
    # only a mathematical symbol is a title's own wording (Ed Sheeran's operators);
    # currency and modifier symbols stand in for letters ("bbno$", a backtick for an
    # apostrophe), which normalization folds away like the punctuation they replace
    for index, char in enumerate(name):
        # a symbol anyascii spells out (∂ -> d) already sits in the normalized name
        if unicodedata.category(char) != "Sm" or create_safe_string(char, True, True):
            return name[:index].casefold()
    return name.casefold()


def _track_positions(tracks: Sequence[Track]) -> dict[tuple[int, int], Track]:
    """Return tracks keyed by their (disc_number, track_number) position."""
    if len({bool(track.disc_number) for track in tracks}) > 1:
        # some tracks report a disc number and others don't: the shape can't be trusted
        return {}
    positions: dict[tuple[int, int], Track] = {}
    for track in tracks:
        if not track.track_number:
            return {}
        key = (track.disc_number or 1, track.track_number)
        if key in positions:
            # duplicate position: the tracklist shape cannot be trusted
            return {}
        positions[key] = track
    return positions


def _has_unknown_disc_layout(tracks: Sequence[Track]) -> bool:
    """Return True if a tracklist reports no disc number at all (an assumed single disc)."""
    return all(not track.disc_number for track in tracks)


def _compare_track_fingerprint(base_track: Track, compare_track: Track) -> AlbumMatchEvidence:
    """Return match evidence for a single album-track position."""
    base_isrcs = _track_isrcs(base_track)
    compare_isrcs = _track_isrcs(compare_track)
    if base_isrcs and compare_isrcs:
        if base_isrcs.isdisjoint(compare_isrcs):
            # both sides tagged an ISRC and they disagree: a different recording/remaster
            return AlbumMatchEvidence.NO_MATCH
        if not base_track.duration or not compare_track.duration:
            return AlbumMatchEvidence.INSUFFICIENT
        if _duration_close(base_track.duration, compare_track.duration, _ISRC_DURATION_TOLERANCE):
            return AlbumMatchEvidence.MATCH
        return AlbumMatchEvidence.INSUFFICIENT

    # no usable ISRC on (at least) one side: fall back to title/version + duration
    if not base_track.name or not compare_track.name:
        return AlbumMatchEvidence.INSUFFICIENT
    if not compare_strings(base_track.name, compare_track.name, strict=True):
        return AlbumMatchEvidence.NO_MATCH
    if not compare_version(base_track.version, compare_track.version):
        return AlbumMatchEvidence.NO_MATCH
    if not base_track.duration or not compare_track.duration:
        return AlbumMatchEvidence.INSUFFICIENT
    if _duration_close(base_track.duration, compare_track.duration, _FALLBACK_DURATION_TOLERANCE):
        return AlbumMatchEvidence.MATCH
    return AlbumMatchEvidence.NO_MATCH


def _track_isrcs(track: Track) -> set[str]:
    """Return the structurally valid, normalized ISRCs tagged on a track."""
    return {
        normalize_external_id(ExternalID.ISRC, value)
        for current_type, value in track.external_ids
        if current_type == ExternalID.ISRC and is_valid_isrc(value)
    }


def _track_version(track: Track) -> str:
    """Return version metadata combined with any version embedded in the title."""
    _, version = parse_title_and_version(track.name, track.version)
    return version


def _track_artist_credits_match(base_track: Track, compare_track: Track) -> bool:
    """Return whether credited artists agree or one provider omitted credits."""
    if not base_track.artists or not compare_track.artists:
        return False
    # Always compare full credit groups; list-level artist matches are too weak here.
    base_credits, base_list_groups = _track_artist_credit_groups(base_track)
    compare_credits, compare_list_groups = _track_artist_credit_groups(compare_track)
    if not (
        _artist_credit_groups_cover(base_credits, compare_credits, base_list_groups)
        or _artist_credit_groups_cover(compare_credits, base_credits, compare_list_groups)
    ):
        return False
    # Shared featured artists are not enough without matching primary artists.
    return _artist_credited(base_track.artists[0].name, compare_credits) and _artist_credited(
        compare_track.artists[0].name, base_credits
    )


def _track_artist_credit_groups(
    track: Track,
) -> tuple[set[frozenset[str]], dict[frozenset[str], frozenset[str]]]:
    """
    Return normalized structured and title-embedded artist credits.

    Also returns comma-only splits for structured credits used by the coverage fallback.
    """
    artist_credits: set[frozenset[str]] = set()
    list_groups: dict[frozenset[str], frozenset[str]] = {}
    for artist in track.artists:
        group = _artist_credit_group(artist.name)
        artist_credits.add(group)
        list_groups[group] = _artist_credit_list_group(artist.name)
    for featured_artists in extract_title_artist_credits(track.name):
        artist_credits.add(_artist_credit_group(featured_artists))
    return artist_credits, list_groups


def _artist_credit_group(name: str) -> frozenset[str]:
    """Return one artist credit as its grouped normalized components."""
    return frozenset(
        _artist_credit_key(artist_name)
        for artist_name in _FEATURED_ARTIST_SPLITTER.split(name)
        if artist_name
    )


def _artist_credit_list_group(name: str) -> frozenset[str]:
    """Return one structured artist credit split only on commas."""
    return frozenset(
        _artist_credit_key(artist_name)
        for artist_name in _ARTIST_LIST_SPLITTER.split(name)
        if artist_name
    )


def _artist_credit_groups_cover(
    source_groups: set[frozenset[str]],
    target_groups: set[frozenset[str]],
    source_list_groups: dict[frozenset[str], frozenset[str]] | None = None,
) -> bool:
    """
    Return whether target credits contain every complete source credit.

    A combined source credit can also match when all of its comma-split members are
    credited separately.
    """
    target_singletons = {next(iter(group)) for group in target_groups if len(group) == 1}
    for group in source_groups:
        if group in target_groups:
            continue
        list_group = (source_list_groups or {}).get(group, group)
        if len(list_group) > 1 and list_group.issubset(target_singletons):
            continue
        return False
    return True


def _artist_credited(name: str, credit_groups: set[frozenset[str]]) -> bool:
    """Return whether an artist name is represented, alone or within a group, among credits."""
    key = _artist_credit_key(name)
    if any(key in group for group in credit_groups):
        return True
    # Composite band names still count if their group, or all comma-split parts, appear.
    own_group = _artist_credit_group(name)
    own_list_group = _artist_credit_list_group(name)
    return len(own_group) > 1 and _artist_credit_groups_cover(
        {own_group}, credit_groups, {own_group: own_list_group}
    )


def _artist_credit_key(name: str) -> str:
    """Return a stable key for an artist credit."""
    return (
        create_safe_string(_without_leading_the(name), True, True)
        or "".join(name.split()).casefold()
    )


def _credit_artist_parts(name: str) -> tuple[str, ...]:
    """Return the normalized artist names of one credit string, in the order it names them."""
    parts = (_artist_credit_key(part) for part in _CREDIT_ARTIST_SPLITTER.split(name) if part)
    return tuple(dict.fromkeys(parts))


def _track_versions_conflict(base_version: str, compare_version_value: str) -> bool:
    """Return whether version metadata identifies different recordings."""
    if compare_version(base_version, compare_version_value):
        return False
    base_tokens = set(_normalize_version_tokens(base_version))
    compare_tokens = set(_normalize_version_tokens(compare_version_value))
    return bool((base_tokens | compare_tokens) & _RECORDING_CONFLICT_VERSION_TOKENS)


def _track_explicit(
    track: Track,
    album: Album | ItemMapping | None = None,
) -> bool | None:
    """Return explicitness from the track or its full album."""
    if track.metadata.explicit is not None:
        return track.metadata.explicit
    album = album or track.album
    if isinstance(album, Album):
        return album.metadata.explicit
    return None


def _same_album_position_matches(base_track: Track, compare_track: Track) -> bool:
    """Return whether track positions agree or duration can stand in for a missing position."""
    if base_track.track_number and compare_track.track_number:
        return (base_track.disc_number or 1, base_track.track_number) == (
            compare_track.disc_number or 1,
            compare_track.track_number,
        )
    return _track_durations_match(base_track, compare_track, _TRACK_DURATION_TOLERANCE)


def _same_album_position_conflicts(
    base_track: Track,
    compare_track: Track,
    base_album: Album | ItemMapping | None,
    compare_album_item: Album | ItemMapping | None,
) -> bool:
    """Return whether tracks occupy different known positions on the same album."""
    if not isinstance(base_album, Album) or not isinstance(compare_album_item, Album):
        return False
    if not _same_album(base_album, compare_album_item):
        return False
    if not base_track.track_number or not compare_track.track_number:
        return False
    return (base_track.disc_number or 1, base_track.track_number) != (
        compare_track.disc_number or 1,
        compare_track.track_number,
    )


def _track_durations_match(base_track: Track, compare_track: Track, tolerance: int) -> bool:
    """Return whether two known track durations are within tolerance."""
    if base_track.duration <= 0 or compare_track.duration <= 0:
        # 0 is the unset default and -1 is the M3U convention for "unknown duration"
        return False
    return _duration_close(base_track.duration, compare_track.duration, tolerance)


def _track_durations_conflict(base_track: Track, compare_track: Track, tolerance: int) -> bool:
    """Return whether both durations are known and fall outside tolerance."""
    if base_track.duration <= 0 or compare_track.duration <= 0:
        # a missing/unknown duration on either side is not evidence of a mismatch
        return False
    return not _duration_close(base_track.duration, compare_track.duration, tolerance)


def _is_missing_remaster_version(base_version: str, compare_version_value: str) -> bool:
    """Return whether one provider omitted remaster-only version metadata."""
    base_tokens = set(_normalize_version_tokens(base_version))
    compare_tokens = set(_normalize_version_tokens(compare_version_value))
    if bool(base_tokens) == bool(compare_tokens):
        return False
    version_tokens = base_tokens or compare_tokens
    return "remaster" in version_tokens and all(
        word == "remaster" or word.isdigit() for word in version_tokens
    )


def _remasters_kept_apart(
    base_item: Track,
    compare_item: Track,
    base_album: Album | ItemMapping | None,
    compare_album_item: Album | ItemMapping | None,
) -> bool:
    """Return whether the matching option keeps two tracks apart as different remasters."""
    if not _keep_remasters_apart:
        return False
    if compare_external_ids(base_item.external_ids, compare_item.external_ids, ExternalID.MB_TRACK):
        # the same track of the same release, whatever its version says
        return False
    # a provider may mark only the album as remastered, so a track without a version takes
    # the album's
    return _remaster_versions_conflict(
        _track_version(base_item) or (base_album.version if base_album else ""),
        _track_version(compare_item) or (compare_album_item.version if compare_album_item else ""),
    )


def _remaster_versions_conflict(base_version: str, compare_version_value: str) -> bool:
    """Return whether only one version names a remaster, or both name different years."""
    base_tokens = set(_normalize_version_tokens(base_version))
    compare_tokens = set(_normalize_version_tokens(compare_version_value))
    base_is_remaster = "remaster" in base_tokens
    if base_is_remaster != ("remaster" in compare_tokens):
        return True
    if not base_is_remaster:
        return False
    # a remaster without a year may be either one, so only two stated years can disagree
    base_years = {token for token in base_tokens if len(token) == 4 and token.isdigit()}
    compare_years = {token for token in compare_tokens if len(token) == 4 and token.isdigit()}
    return bool(base_years and compare_years) and base_years.isdisjoint(compare_years)


def _album_years_match(
    base_album: Album | ItemMapping | None,
    compare_album_item: Album | ItemMapping | None,
) -> bool:
    """Return whether two full albums declare the same release year."""
    return bool(
        isinstance(base_album, Album)
        and isinstance(compare_album_item, Album)
        and base_album.year
        and base_album.year == compare_album_item.year
    )


def _duration_close(base_duration: float, compare_duration: float, tolerance: int) -> bool:
    """Return True if two track durations (in seconds) are within tolerance."""
    return abs(base_duration - compare_duration) <= tolerance


def _finalize_album_evidence(
    ambiguous: bool,
    base_tracks: Sequence[Track] | None,
    compare_tracks: Sequence[Track] | None,
) -> AlbumMatchEvidence:
    """Combine an album's metadata ambiguity with an optional track fingerprint override."""
    fingerprint_evidence = compare_album_track_fingerprint(base_tracks, compare_tracks)
    if fingerprint_evidence == AlbumMatchEvidence.NO_MATCH:
        # a conflicting tracklist is decisive even if the album's own metadata looked fine
        return AlbumMatchEvidence.NO_MATCH
    if not ambiguous:
        return AlbumMatchEvidence.MATCH
    return fingerprint_evidence
