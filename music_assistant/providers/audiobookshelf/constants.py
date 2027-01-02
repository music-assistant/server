"""Constants for Audiobookshelf provider."""

from enum import StrEnum

from aioaudiobookshelf.schema.shelf import ShelfId as AbsShelfId
from aiohttp import hdrs
from aiohttp.client import ClientTimeout

# AIOHTTP
# we use twice the default values
AIOHTTP_TIMEOUT = ClientTimeout(total=10 * 60, sock_connect=60)
# a part may stream for hours, only a stalled server is an error
PART_STREAM_TIMEOUT = ClientTimeout(total=None, sock_connect=60, sock_read=60)
PART_STREAM_CHUNK_SIZE = 64 * 1024
# what ffmpeg needs to read and seek in a proxied part
PART_STREAM_HEADERS = (
    hdrs.ACCEPT_RANGES,
    hdrs.CONTENT_LENGTH,
    hdrs.CONTENT_RANGE,
    hdrs.CONTENT_TYPE,
)

# expire after 5 min of not using them
STREAMDETAILS_EXPIRATION_S = 300

# CONFIG
CONF_URL = "url"
CONF_OLD_TOKEN = "token"  # noqa: S105 - config key
CONF_API_TOKEN = "api_token"  # with jwt api token (>= v2.26)  # noqa: S105 - config key
# optionally hide podcasts with no episodes
CONF_HIDE_EMPTY_PODCASTS = "hide_empty_podcasts"
# optionally show a series within the larger one that has all its books
CONF_NEST_SERIES = "nest_series"

# CACHE
CACHE_CATEGORY_LIBRARIES = 0
CACHE_KEY_LIBRARIES = "libraries"

# lets one pass over the library share the user's progress; cleared on every progress change
MEDIA_PROGRESS_CACHE_SECONDS = 60

# abs emits user_updated on every progress patch, so let a burst settle first
USER_UPDATED_DEBOUNCE_SECONDS = 5


# BROWSE
class AbsBrowsePaths(StrEnum):
    """Path prefixes for browse view."""

    LIBRARIES_BOOK = "lb"
    LIBRARIES_PODCAST = "lp"
    AUTHORS = "a"
    NARRATORS = "n"
    SERIES = "s"
    COLLECTIONS = "c"
    AUDIOBOOKS = "b"
    PODCASTS = "p"
    PLAYLISTS = "pl"


class AbsBrowseItemsBookTranslationKey(StrEnum):
    """translation keys in browse view for books."""

    AUTHORS = "authors"
    NARRATORS = "narrators"
    SERIES = "series_plural"
    COLLECTIONS = "collections"
    PLAYLISTS = "playlists"  # not abs specific
    AUDIOBOOKS = "audiobooks"  # not abs specific
    AUDIOBOOKS_LIBRARY = "audiobooks_library"


class AbsBrowseItemsPodcastTranslationKey(StrEnum):
    """Folder names in browse view for podcasts."""

    PLAYLISTS = "playlists"  # not abs specific
    PODCASTS = "podcasts"  # not abs specific
    PODCASTS_LIBRARY = "podcasts_library"


ABS_BROWSE_ITEMS_BOOK_TO_PATH: dict[str, str] = {
    AbsBrowseItemsBookTranslationKey.AUTHORS: AbsBrowsePaths.AUTHORS,
    AbsBrowseItemsBookTranslationKey.NARRATORS: AbsBrowsePaths.NARRATORS,
    AbsBrowseItemsBookTranslationKey.SERIES: AbsBrowsePaths.SERIES,
    AbsBrowseItemsBookTranslationKey.COLLECTIONS: AbsBrowsePaths.COLLECTIONS,
    AbsBrowseItemsBookTranslationKey.AUDIOBOOKS: AbsBrowsePaths.AUDIOBOOKS,
    AbsBrowseItemsBookTranslationKey.AUDIOBOOKS_LIBRARY: AbsBrowsePaths.AUDIOBOOKS,
    AbsBrowseItemsBookTranslationKey.PLAYLISTS: AbsBrowsePaths.PLAYLISTS,
}

ABS_BROWSE_ITEMS_PODCAST_TO_PATH: dict[str, str] = {
    AbsBrowseItemsPodcastTranslationKey.PODCASTS: AbsBrowsePaths.PODCASTS,
    AbsBrowseItemsPodcastTranslationKey.PODCASTS_LIBRARY: AbsBrowsePaths.PODCASTS,
    AbsBrowseItemsPodcastTranslationKey.PLAYLISTS: AbsBrowsePaths.PLAYLISTS,
}

ABS_SHELF_ID_ICONS: dict[str, str] = {
    AbsShelfId.LISTEN_AGAIN: "mdi-book-refresh-outline",
    AbsShelfId.CONTINUE_LISTENING: "mdi-clock-outline",
    AbsShelfId.CONTINUE_SERIES: "mdi-play-box-multiple-outline",
    AbsShelfId.RECOMMENDED: "mdi-lightbulb-outline",
    AbsShelfId.RECENTLY_ADDED: "mdi-plus-box-multiple-outline",
    AbsShelfId.EPISODES_RECENTLY_ADDED: "mdi-plus-box-multiple-outline",
    AbsShelfId.RECENT_SERIES: "mdi-bookshelf",
    AbsShelfId.NEWEST_AUTHORS: "mdi-plus-box-multiple-outline",
    AbsShelfId.NEWEST_EPISODES: "mdi-plus-box-multiple-outline",
    AbsShelfId.DISCOVER: "mdi-magnify",
}

# shelves shown on the home screen by default, the others are off until the user turns them on
ABS_SHELF_IDS_ENABLED_BY_DEFAULT: frozenset[str] = frozenset(
    {AbsShelfId.CONTINUE_SERIES, AbsShelfId.RECENTLY_ADDED}
)

# for some keys there already is a good MA variant
# note: recommendation keys are in a subdict
ABS_SHELF_ID_TRANSLATION_KEY: dict[str, str] = {
    AbsShelfId.LISTEN_AGAIN: "listen_again",
    AbsShelfId.CONTINUE_LISTENING: "in_progress_items",
    AbsShelfId.CONTINUE_SERIES: "in_progress_series",
    AbsShelfId.RECOMMENDED: "recommended",
    AbsShelfId.RECENTLY_ADDED: "recently_added",
    AbsShelfId.EPISODES_RECENTLY_ADDED: "episodes_recently_added",
    AbsShelfId.RECENT_SERIES: "recent_series",
    AbsShelfId.NEWEST_AUTHORS: "newest_authors",
    AbsShelfId.NEWEST_EPISODES: "newest_episodes",
    AbsShelfId.DISCOVER: "discover",
}
