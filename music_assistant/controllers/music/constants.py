"""Constants for the music controller."""

from __future__ import annotations

from typing import Final

from music_assistant_models.enums import MediaType, SortDirection, SortField

CONF_RESET_DB = "reset_db"
DEFAULT_SYNC_INTERVAL = 12 * 60  # default sync interval in minutes
# the playlog stores whole seconds, so closer resume positions count as unchanged
RESUME_POSITION_TOLERANCE_SECONDS: Final[int] = 2

# kinds of item that are never stored in the library: audio sources and sound effects are
# live provider content, and of a podcast only the podcast itself is stored, not its episodes
NON_LIBRARY_MEDIA_TYPES: Final[tuple[MediaType, ...]] = (
    MediaType.AUDIO_SOURCE,
    MediaType.SOUND_EFFECT,
    MediaType.PODCAST_EPISODE,
)

CONF_SYNC_INTERVAL = "sync_interval"
CONF_DELETED_PROVIDERS = "deleted_providers"
CONF_KEEP_REMASTERS_APART: Final[str] = "keep_remasters_apart"
CONF_USE_GENRE_TAGS_AS_IS: Final[str] = "use_genre_tags_as_is"
# whether the genre library is still due to be rebuilt
CONF_GENRE_REBUILD_DUE: Final[str] = "genre_rebuild_due"
# setup_data key: the account a provider instance is bound to
CONF_BOUND_ACCOUNT_ID: Final[str] = "bound_account_id"

DB_SCHEMA_VERSION: Final[int] = 79
# headroom kept free on top of what moving the audio analysis out of library.db writes
DB_FREE_SPACE_MARGIN: Final[int] = 100 * 1024 * 1024

# tracks longer that this will not be included in radio mode
RADIO_TRACK_MAX_DURATION_SECS: Final[int] = 20 * 60
DYNAMIC_RADIO_BASE_SAMPLE_SIZE: Final[int] = 5
DYNAMIC_RADIO_DYNAMIC_TARGET: Final[int] = 25
# similar tracks the random walk from a single track seed collects before it stops; it takes
# several hops to reach, so the batches of that seed vary
DYNAMIC_RADIO_WALK_TARGET: Final[int] = 50

CACHE_CATEGORY_SEARCH_RESULTS: Final[int] = 10
# the listings assembled from the providers (the tracks of an album, ...), kept as a whole
CACHE_CATEGORY_LISTINGS: Final[int] = 11
# which item on a music service an external id (a MusicBrainz id, ISRC or barcode) was found as
CACHE_CATEGORY_EXTERNAL_IDS: Final[int] = 12
# how long that item is handed out without looking the external id up again
EXTERNAL_ID_CACHE_EXPIRATION: Final[int] = 7 * 24 * 3600
# the form in which an item known only by an external id was listed, before it is looked up
CACHE_CATEGORY_LISTED_EXTERNAL_ITEMS: Final[int] = 13
# how long that form is kept for a client that names the item by its uri alone
LISTED_EXTERNAL_ITEM_CACHE_EXPIRATION: Final[int] = 30 * 24 * 3600
# the albums a streaming service was found not to have a playable copy of
CACHE_CATEGORY_MISSING_ALBUM_COPIES: Final[int] = 14
# how long that service is not searched again for the album
MISSING_ALBUM_COPY_CACHE_EXPIRATION: Final[int] = 7 * 24 * 3600
# how long an assembled listing is served without asking the providers again
LISTING_CACHE_EXPIRATION: Final[int] = 15 * 60
# how many next pages one request for a page of a listing may fetch from its source, so a page
# that the filters empty does not end the scrolling early
MAX_LISTING_EXTENSIONS: Final[int] = 2
# a browse folder can show what is live right now, so it is kept just long enough to page
# through it
BROWSE_CACHE_EXPIRATION: Final[int] = 2 * 60
# a plugin does not tell when a playlist it composes changes, so that is kept just as briefly
PLUGIN_PLAYLIST_CACHE_EXPIRATION: Final[int] = 2 * 60
# how many similar artists or tracks the providers are asked for, the size of such a listing
SIMILAR_ITEMS_LIMIT: Final[int] = 25
# how many results a provider search for a match returns: a match is among the best hits,
# and a deeper search costs a provider that pages its search (such as Spotify) more requests
MATCH_SEARCH_LIMIT: Final[int] = 10
# how many of an artist's tracks, and of its albums, are searched for to match the artist
MATCH_REFERENCE_LIMIT: Final[int] = 10

# max time to wait for a single provider's search results before
# contributing empty results for it, so one slow provider can never block
# the whole search; the provider search itself continues in the background
# so its result is cached and available for a next search request
SEARCH_PROVIDER_SOFT_TIMEOUT: Final[int] = 8
# absolute max time a (background) provider search may run,
# rate limited providers can be very slow to respond
SEARCH_PROVIDER_HARD_TIMEOUT: Final[int] = 120
# how long to cache raw per-provider search results; streaming catalogs barely
# change so they can be cached a lot longer than local providers where the
# user may add or change content at any time
SEARCH_CACHE_EXPIRATION_STREAMING_PROVIDER: Final[int] = 24 * 3600
SEARCH_CACHE_EXPIRATION_LOCAL_PROVIDER: Final[int] = 900
# how long to cache combined search results (fast path for repeated searches)
SEARCH_CACHE_EXPIRATION_COMBINED: Final[int] = 600

# max time to wait for a single recommendation row's item fetch before skipping
# the row, so one slow provider row can never block an items request
RECOMMENDATIONS_ITEMS_TIMEOUT: Final[int] = 30

# max time to wait for a single provider's recommendation rows; rows are
# contractually fast (no live backend calls) so a short timeout suffices
RECOMMENDATIONS_ROWS_TIMEOUT: Final[int] = 5

# browse scheme under which every recommendation row can be opened in full
RECOMMENDATIONS_BROWSE_SCHEME: Final[str] = "discover"

# browse scheme of the folder that holds the live sources
LIVE_SOURCES_BROWSE_SCHEME: Final[str] = "live_sources"
PROVIDER_GROUP_BROWSE_PREFIX: Final[str] = "browse_group--"

# max items a library recommendation row returns when browsed in full,
# instead of the handful its Discover row shows
RECOMMENDATIONS_BROWSE_LIMIT: Final[int] = 500

# how long after a provider is loaded its library sync runs for the first time,
# leaving the rest of the startup work room to settle first
INITIAL_SYNC_DELAY: Final[int] = 10

DATABASE_CLEANUP_TASK_ID: Final[str] = "music_database_cleanup"
PROVIDER_MAPPING_CORRECTION_TASK_ID: Final[str] = "music_provider_mapping_correction"
MUSIC_SYNC_COMPLETION_CHECK_TASK_ID: Final[str] = "music_sync_completion_check"
TRACK_RECONCILIATION_TASK_ID: Final[str] = "music_track_reconciliation"
UNAVAILABLE_MAPPING_CHECK_TASK_ID: Final[str] = "music_unavailable_mapping_check"

# number of duplicate track candidate pairs examined per reconciliation run
TRACK_RECONCILIATION_BATCH_SIZE: Final[int] = 100

# where the duplicate track walk left off, stored so a restart resumes instead of starting
# over: the pair last examined as [item_id, item_id], or an empty list once the walk has
# reached the end of the library
CONF_TRACK_RECONCILIATION_CURSOR: Final[str] = "track_reconciliation_cursor"
# whether a sync has added content that the walk still owes another pass
CONF_TRACK_RECONCILIATION_RESCAN_DUE: Final[str] = "track_reconciliation_rescan_due"
# max difference in seconds between two track durations to still consider them the same
# recording; matches the widest duration window compare_track is willing to accept
TRACK_RECONCILIATION_MAX_DURATION_DELTA: Final[int] = 8

# ORDER BY expression per sort field, with `{prefix}` standing for the "<table>." qualifier
# of the columns (empty when the listing is a derived query). ARTIST_NAME joins another table,
# so the media controllers that offer it render it themselves.
BASE_SORT_FIELD_SQL: Final[dict[SortField, str]] = {
    SortField.NAME: "{prefix}search_name",
    SortField.SORT_NAME: "{prefix}search_sort_name",
    SortField.TIMESTAMP_ADDED: "{prefix}timestamp_added",
    SortField.TIMESTAMP_MODIFIED: "{prefix}timestamp_modified",
    SortField.LAST_PLAYED: "{prefix}last_played",
    SortField.PLAY_COUNT: "{prefix}play_count",
    SortField.DURATION: "{prefix}duration",
    SortField.YEAR: "{prefix}year",
    SortField.POSITION: "{prefix}position",
    SortField.RANDOM: "RANDOM()",
    # least played first, shuffled within equal play counts
    SortField.RANDOM_PLAY_COUNT: "COALESCE({prefix}play_count, 0), RANDOM()",
}

# sort fields served from a random sample of the matching rows
RANDOM_SORT_FIELDS: Final[frozenset[SortField]] = frozenset(
    {SortField.RANDOM, SortField.RANDOM_PLAY_COUNT}
)

# the deprecated sort keys (order_by of the listings, sort_by of play requests) and the typed
# sort each one stands for
LEGACY_SORT_KEYS: Final[dict[str, tuple[SortField, SortDirection | None]]] = {
    "name": (SortField.NAME, SortDirection.ASC),
    "name_desc": (SortField.NAME, SortDirection.DESC),
    "duration": (SortField.DURATION, SortDirection.ASC),
    "duration_desc": (SortField.DURATION, SortDirection.DESC),
    "sort_name": (SortField.SORT_NAME, SortDirection.ASC),
    "sort_name_desc": (SortField.SORT_NAME, SortDirection.DESC),
    "timestamp_added": (SortField.TIMESTAMP_ADDED, SortDirection.ASC),
    "timestamp_added_desc": (SortField.TIMESTAMP_ADDED, SortDirection.DESC),
    "timestamp_modified": (SortField.TIMESTAMP_MODIFIED, SortDirection.ASC),
    "timestamp_modified_desc": (SortField.TIMESTAMP_MODIFIED, SortDirection.DESC),
    "last_played": (SortField.LAST_PLAYED, SortDirection.ASC),
    "last_played_desc": (SortField.LAST_PLAYED, SortDirection.DESC),
    "play_count": (SortField.PLAY_COUNT, SortDirection.ASC),
    "play_count_desc": (SortField.PLAY_COUNT, SortDirection.DESC),
    "year": (SortField.YEAR, SortDirection.ASC),
    "year_desc": (SortField.YEAR, SortDirection.DESC),
    "position": (SortField.POSITION, SortDirection.ASC),
    "position_desc": (SortField.POSITION, SortDirection.DESC),
    "artist_name": (SortField.ARTIST_NAME, SortDirection.ASC),
    "artist_name_desc": (SortField.ARTIST_NAME, SortDirection.DESC),
    "album_artist_name": (SortField.ARTIST_NAME, SortDirection.ASC),
    "album_artist_name_desc": (SortField.ARTIST_NAME, SortDirection.DESC),
    "track_artist_name": (SortField.ARTIST_NAME, SortDirection.ASC),
    "track_artist_name_desc": (SortField.ARTIST_NAME, SortDirection.DESC),
    # the album and playlist pages of the web frontend send these with a play request
    "artist": (SortField.ARTIST_NAME, SortDirection.ASC),
    "album": (SortField.ALBUM_NAME, SortDirection.ASC),
    "track_number": (SortField.TRACK_NUMBER, SortDirection.ASC),
    "favorite_timestamp": (SortField.FAVORITE_TIMESTAMP, SortDirection.ASC),
    "favorite_timestamp_desc": (SortField.FAVORITE_TIMESTAMP, SortDirection.DESC),
    "random": (SortField.RANDOM, None),
    "random_play_count": (SortField.RANDOM_PLAY_COUNT, None),
}

# max number of library rows that may share one normalized title before the duplicate track
# walk skips that title. Pairing the rows of a title is quadratic in their count, and a title
# held by hundreds of rows is a generic one rather than a duplicate
TRACK_RECONCILIATION_MAX_TITLE_ROWS: Final[int] = 200
# Audio analysis rows are moved out of library.db in batches of this many rows, one
# transaction each.
AUDIO_ANALYSIS_MOVE_BATCH_SIZE: Final[int] = 5000
# Legacy analysis JSON rows are packed while they move, in cursor batches of this size, one
# transaction each; a fully analysed row is ~230 KB of JSON, so a batch is held in memory
# twice (decoded and packed) while it converts. Progress is logged once per this many rows.
AUDIO_ANALYSIS_PACK_BATCH_SIZE: Final[int] = 100
AUDIO_ANALYSIS_PACK_PROGRESS_ROWS: Final[int] = 2000
# a collapsed collection shows the covers of its first items with a thumb as a stack
COLLECTION_COVER_COUNT: Final[int] = 3
# the collections of an audiobook; without the check, one damaged row would fail the
# creation of the index on this expression, and with it the startup
AUDIOBOOK_COLLECTIONS_SQL: Final[str] = (
    "CASE WHEN json_valid(metadata) THEN json_extract(metadata, '$.collections') END"
)
# whether the sequence of a collection entry (iter_coll) is a number
COLLECTION_SEQUENCE_IS_NUMERIC_SQL: Final[str] = """CASE
                            WHEN json_type(iter_coll.value, '$.sequence') IN ('integer', 'real')
                            THEN 1
                            WHEN json_type(iter_coll.value, '$.sequence') = 'text'
                                AND json_valid(json_extract(iter_coll.value, '$.sequence'))
                            THEN CASE
                                WHEN json_type(json_extract(iter_coll.value, '$.sequence'))
                                    IN ('integer', 'real')
                                THEN 1
                                ELSE 0
                            END
                            ELSE 0
                        END"""
# the order of the items within a collection
COLLECTION_SEQUENCE_ORDER_SQL: Final[str] = """
                -- null case
                CASE WHEN collection_sequence IS NULL THEN 1 ELSE 0 END,
                -- numeric before text
                CASE WHEN collection_sequence_is_numeric THEN 0 ELSE 1 END,
                -- order NUMERIC
                CASE WHEN collection_sequence_is_numeric
                    THEN CAST(collection_sequence AS REAL)
                END,
                -- order TEXT
                CASE WHEN NOT collection_sequence_is_numeric
                    THEN collection_sequence
                END COLLATE NOCASE,
                -- order by media name if no sequence given
                CASE
                    WHEN collection_sequence IS NULL
                    THEN media_name
                END COLLATE NOCASE"""
