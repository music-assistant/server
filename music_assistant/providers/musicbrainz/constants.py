"""Shared constants for the MusicBrainz provider."""

from __future__ import annotations

from music_assistant_models.enums import AlbumType, LinkType, MediaType, ProviderFeature

# the public MusicBrainz website, for links shown to users; lookups go to our mirror instead
MUSICBRAINZ_WEB_URL = "https://musicbrainz.org"
MAGICISRC_URL = "https://magicisrc.kepstin.ca/"

LUCENE_SPECIAL = r'([+\-&|!(){}\[\]\^"~*?:\\\/])'

# A recording search lists only a few of the releases a song appeared on, and for a much
# reissued song those can all be reissues. The release group knows when it was first
# released, but a group that predates the listed releases by only a few years is usually
# just a single issued ahead of its album or a regional edition, where the listed release
# is the safer answer. Only a wider gap means the search saw nothing but reissues.
# Measured against hand-dated songs: a smaller gap corrects as often as it misleads.
MIN_FIRST_RELEASE_CORRECTION_YEARS = 5

SUPPORTED_FEATURES: set[ProviderFeature] = {
    ProviderFeature.ARTIST_METADATA,
    ProviderFeature.ALBUM_METADATA,
    ProviderFeature.TRACK_METADATA,
    ProviderFeature.RECOMMENDATIONS,
}

# Mapping from MusicBrainz URL relation "type" slug to our LinkType enum.
# See https://musicbrainz.org/relationships/artist-url for the full set.
URL_RELATION_TYPE_MAPPING: dict[str, LinkType] = {
    "wikipedia": LinkType.WIKIPEDIA,
    "allmusic": LinkType.ALLMUSIC,
    "last.fm": LinkType.LASTFM,
    "discogs": LinkType.DISCOGS,
    "official homepage": LinkType.WEBSITE,
}

# Social network relations use a single MB type but multiple destinations,
# so we sniff the URL host to pick a more specific LinkType.
SOCIAL_HOST_MAPPING: tuple[tuple[str, LinkType], ...] = (
    ("facebook.com", LinkType.FACEBOOK),
    ("instagram.com", LinkType.INSTAGRAM),
    ("tiktok.com", LinkType.TIKTOK),
    ("twitter.com", LinkType.TWITTER),
    ("x.com", LinkType.TWITTER),
)

# The MusicBrainz entity a media type identifies with, as named in URL relations.
URL_RELATION_ENTITY: dict[MediaType, str] = {
    MediaType.ARTIST: "artist",
    MediaType.ALBUM: "release",
    MediaType.TRACK: "recording",
}

# Provider domains whose items MusicBrainz links to by a canonical share URL, in the
# order they are reverse-looked up: the most widely linked services first.
REVERSE_URL_DOMAINS: tuple[str, ...] = (
    "spotify",
    "deezer",
    "tidal",
    "apple_music",
    "ytmusic",
    "qobuz",
)

# Public catalog hosts whose item URLs MusicBrainz stores as the provider hands them out, so
# a mapping's own URL can be reverse-looked up. A local server's URL never leaves the house.
REVERSE_URL_HOSTS: tuple[str, ...] = (
    "open.spotify.com",
    "tidal.com",
    "deezer.com",
    "music.apple.com",
    "music.youtube.com",
    "soundcloud.com",
    "bandcamp.com",
)

# Bounds on the requests one identity resolution spends per lookup leg.
MAX_REVERSE_URL_LOOKUPS = 3
MAX_REF_ITEMS = 3
MAX_BARCODE_DETAIL_FETCHES = 2
MAX_NAME_SEARCH_DETAIL_FETCHES = 2
# A track list search checks the likeliest edition of every album by the name first, so
# this also bounds how many albums of one name it tells apart.
MAX_TRACK_LIST_DETAIL_FETCHES = 4
# MusicBrainz' per-request maximum. A release group with more editions than fit on one
# page is not identified at all, and an artist's discography is browsed in pages of this
# size, so the page is as large as it can be.
RELEASE_GROUP_BROWSE_LIMIT = 100
# A heavily reissued album has more releases than fit on one page. Resolving it to the
# music providers needs its likeliest editions only, so that browse is cut off after this
# many pages.
RELEASE_BROWSE_MAX_PAGES = 3

# An artist's discography is cut off after this many pages: a composer's catalog runs into
# thousands of release groups, and each page is one more request to the mirror.
DISCOGRAPHY_MAX_PAGES = 10
# The release group types that make up a discography: a broadcast or other type is noise.
DISCOGRAPHY_PRIMARY_TYPES: tuple[str, ...] = ("Album", "EP", "Single")
# MusicBrainz' own website overview of an artist: it leaves out the release groups that only
# hold promotional, bootleg or pseudo-releases, which no music service offers.
DISCOGRAPHY_RELEASE_GROUP_STATUS = "website-default"
# The releases of an artist's discography, browsed for their streaming links, are cut off
# after this many pages: a much released artist has thousands.
DISCOGRAPHY_RELEASE_MAX_PAGES = 10

# A recording's length may deviate this much from the track's duration and still be it.
RECORDING_LENGTH_TOLERANCE_MS = 8000

# MusicBrainz release group types to album types; a secondary type (in this order of
# precedence) overrides the primary type.
SECONDARY_TYPE_MAPPING: dict[str, AlbumType] = {
    "Compilation": AlbumType.COMPILATION,
    "Soundtrack": AlbumType.SOUNDTRACK,
    "Live": AlbumType.LIVE,
}
PRIMARY_TYPE_MAPPING: dict[str, AlbumType] = {
    "Album": AlbumType.ALBUM,
    "Single": AlbumType.SINGLE,
    "EP": AlbumType.EP,
}
