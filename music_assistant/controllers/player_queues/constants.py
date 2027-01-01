"""Constants for the player queues controller."""

from __future__ import annotations

import re
from enum import StrEnum

from music_assistant_models.enums import AlbumType, MediaType

from music_assistant.controllers.streams.constants import (
    BUFFER_INACTIVITY_TIMEOUT,
    STREAM_MAX_LEAD_OUT_SECONDS,
)

CONF_DEFAULT_ENQUEUE_SELECT_ARTIST = "default_enqueue_select_artist"
CONF_DEFAULT_ENQUEUE_SELECT_ALBUM = "default_enqueue_select_album"

ENQUEUE_SELECT_ARTIST_DEFAULT_VALUE = "prefer_library"
ENQUEUE_SELECT_ALBUM_DEFAULT_VALUE = "all_tracks"

CONF_DEFAULT_ENQUEUE_ORDER_ARTIST = "default_enqueue_order_artist"


class ArtistOrder(StrEnum):
    """Enum with the orders an artist's tracks can play in."""

    SHUFFLED_TRACKS = "shuffled_tracks"
    RANDOM_ALBUMS = "random_albums"
    ALBUMS_BY_RELEASE = "albums_by_release"

    @property
    def plays_albums(self) -> bool:
        """Return True when the order plays the artist's albums one after the other."""
        return self is not ArtistOrder.SHUFFLED_TRACKS


ENQUEUE_ORDER_ARTIST_DEFAULT_VALUE = ArtistOrder.SHUFFLED_TRACKS.value
# the album types an album order leaves out, as their songs are mostly on the artist's albums.
# A local collection may hold only an artist's compilation, so a compilation still plays
LIBRARY_ALBUM_SKIPPED_TYPES = frozenset({AlbumType.SINGLE})

CONF_DEFAULT_ENQUEUE_OPTION_ARTIST = "default_enqueue_option_artist"
CONF_DEFAULT_ENQUEUE_OPTION_ALBUM = "default_enqueue_option_album"
CONF_DEFAULT_ENQUEUE_OPTION_TRACK = "default_enqueue_option_track"
CONF_DEFAULT_ENQUEUE_OPTION_GENRE = "default_enqueue_option_genre"
CONF_DEFAULT_ENQUEUE_OPTION_LIVE_SOURCES = "default_enqueue_option_live_sources"
CONF_DEFAULT_ENQUEUE_OPTION_PLAYLIST = "default_enqueue_option_playlist"
CONF_DEFAULT_ENQUEUE_OPTION_AUDIOBOOK = "default_enqueue_option_audiobook"
CONF_DEFAULT_ENQUEUE_OPTION_PODCAST = "default_enqueue_option_podcast"
CONF_DEFAULT_ENQUEUE_OPTION_SOUND_EFFECT = "default_enqueue_option_sound_effect"
CONF_DEFAULT_ENQUEUE_OPTION_PODCAST_EPISODE = "default_enqueue_option_podcast_episode"
CONF_DEFAULT_ENQUEUE_OPTION_FOLDER = "default_enqueue_option_folder"
CONF_DEFAULT_ENQUEUE_OPTION_COLLECTION = "default_enqueue_option_collection"
# an enqueue default (tracks only) that keeps a queue in use and replaces an idle one
ENQUEUE_OPTION_AUTO = "auto"

CONF_DEFAULT_PLAY_ACTION_ALBUM_TRACK = "default_play_action_album_track"
CONF_DEFAULT_PLAY_ACTION_PLAYLIST_TRACK = "default_play_action_playlist_track"

PLAY_ACTION_PLAY_FROM_HERE = "play_from_here"
PLAY_ACTION_PLAY_TRACK = "play_track"
PLAY_ACTION_TRACK_DEFAULT_VALUE = PLAY_ACTION_PLAY_FROM_HERE

CONF_AUTOPLAY_MODE = "autoplay_mode"
CONF_AUTOPLAY_PLAYLIST = "autoplay_playlist"
CONF_AUTOPLAY_ENABLED = "autoplay_enabled"
CONF_CROSSFADE_ENABLED = "crossfade_enabled"

# global defaults the per-queue autoplay/crossfade toggles follow when not overridden
DEFAULT_AUTOPLAY_ENABLED = True
DEFAULT_CROSSFADE_ENABLED = False

# seconds a queue may stay paused before it is stopped. Capped a minute below the time after
# which an unread AudioBuffer releases its audio (a longer pause could not resume), and not
# every player can stay paused for long
CONF_PAUSE_TIMEOUT = "pause_timeout"
DEFAULT_PAUSE_TIMEOUT = 30
PAUSE_TIMEOUT_RANGE = (30, BUFFER_INACTIVITY_TIMEOUT - 60)

# user preference: the seconds an audiobook or episode rewinds when it resumes (0 = off)
PREF_REWIND_ON_RESUME = "rewind_on_resume"
# user preference: rewind less after a short pause, up to those seconds after a long one
PREF_REWIND_GROWS_WITH_PAUSE = "rewind_grows_with_pause"
# no rewind after a shorter pause, which also covers a restart of the stream
REWIND_MIN_PAUSE = 60
# the growing rewind starts at this and reaches the user's seconds after the full pause
REWIND_MIN_SECONDS = 5
REWIND_FULL_PAUSE = 3600

CONF_SMART_SHUFFLE_ENABLED = "smart_shuffle_enabled"
CONF_SMART_SHUFFLE_SONG_RECENCY = "smart_shuffle_song_recency"
CONF_SMART_SHUFFLE_ARTIST_RECENCY = "smart_shuffle_artist_recency"
CONF_SMART_SHUFFLE_DUPLICATE_GAP = "smart_shuffle_duplicate_gap"

# window preset values are stored in seconds (0 = off)
SMART_SHUFFLE_SONG_RECENCY_DEFAULT = 7 * 24 * 3600
SMART_SHUFFLE_ARTIST_RECENCY_DEFAULT = 30 * 60
SMART_SHUFFLE_DUPLICATE_GAP_DEFAULT = 3 * 3600

# preset window values in seconds for the smart-shuffle recency selects (0 = off);
# the per-option titles live in strings.json (config_entries.<key>.options.<seconds>)
SMART_SHUFFLE_SONG_RECENCY_OPTIONS = (
    0,
    3600,
    14400,
    43200,
    86400,
    259200,
    604800,
    1209600,
    2419200,
)
SMART_SHUFFLE_ARTIST_RECENCY_OPTIONS = (0, 300, 900, 1800, 3600, 7200)
SMART_SHUFFLE_DUPLICATE_GAP_OPTIONS = (0, 3600, 7200, 10800, 14400, 21600, 28800, 43200, 86400)
# Smart Fades ordering reads the stored analysis of every item it orders and only reorders inside a
# batch of upcoming items, the size of a dynamic refill batch. A shuffle orders the first batch, and
# playback orders the next one when it gets close, so smart shuffle still decides which tracks play.
SMART_FADE_ORDERING_BATCH = 25
# playback orders the next batch while this many ordered items are still ahead of it
SMART_FADE_ORDERING_LEAD = 5

# Managed-pool sizing: a queue with dynamic sources is kept as a small bounded pool, topped up
# near the end instead of enqueuing thousands of tracks.
MANAGED_POOL_TARGET = 25
MANAGED_POOL_MAX = 50
# A finite (TRACKS) source is materialized into its own deque and dequeued progressively. This caps
# how many of its tracks are held in memory at once; a larger source pages the remainder in as the
# deque drains, so a huge playlist or a bulk manual enqueue can't balloon internal state.
MANAGED_POOL_SOURCE_CAP = 250

# A queue runs low once fewer than this many items are left, counting its current item, and is
# topped up this many seconds later.
RUNNING_LOW_ITEMS = 5
REFILL_DELAY = 5

# Media types that are not a pool of tracks to shuffle: an album is sequenced by its artist, a
# podcast or audiobook only makes sense front to back, and a radio station is a single endless
# stream. Starting one of these plays it as it comes, switching the queue's shuffle off with it,
# unless the caller asks for shuffle explicitly. Every other type (playlist, artist, genre, ...)
# keeps whatever the queue is set to. An artist counts as sequenced too when it plays its albums
# under an album order. Top tracks, an artist without albums, and authors or narrators keep the
# queue's shuffle.
ORDERED_MEDIA_TYPES = (
    MediaType.ALBUM,
    MediaType.AUDIOBOOK,
    MediaType.PODCAST,
    MediaType.PODCAST_EPISODE,
    MediaType.RADIO,
)

CACHE_CATEGORY_PLAYER_QUEUE_STATE = 0
CACHE_CATEGORY_PLAYER_QUEUE_ITEMS = 1
# the saved state and items of a queue are user data, not a disposable cache: keep them for years
QUEUE_CACHE_EXPIRATION = 86400 * 3650
# A queue that has an id of its own, rather than its player's, has the prefix and 16 random
# hex characters.
QUEUE_ID_PREFIX = "mq_"
QUEUE_ID_PATTERN = re.compile(rf"{QUEUE_ID_PREFIX}[0-9a-f]{{16}}")

# A play command is only complete once the player actually reports playback: several player
# implementations return from play_media as soon as the start command is out while the device
# needs another moment to connect and start (AirPlay anchors its audible start in the future).
# The play action - and with it the UI's in-progress indication - is held until the player
# reports PLAYING, capped by this timeout so a player that never reports state can't block.
PLAYBACK_START_TIMEOUT = 5.0
# Seconds a stop that breaks off a next or a previous waits for the player to report that it
# stopped. Until then it still reports the item before it, which the queue already left.
PLAYBACK_STOP_TIMEOUT = 5.0
# Seconds a play request may spend resolving what to play (e.g. a big artist or playlist fetched
# through a throttled provider) while it holds the playback lock; it fails when that runs out.
PLAY_REQUEST_RESOLVE_TIMEOUT = 60

# The queue's cached state/items are written through a debounced timer, so a burst of updates (or
# the per-track updates during playback) collapses into a single write instead of hitting the cache
# db on every signal_update.
QUEUE_CACHE_SAVE_DELAY = 5
# How long the shutdown waits for a playing queue's player to stop, so a player that never
# answers can't keep the queues from being saved.
QUEUE_SHUTDOWN_STOP_TIMEOUT = 5
# Bumped when the on-disk queue cache layout changes in a way older code can't read; a version
# mismatch makes the restore fall back to a clean queue instead of trusting incompatible data.
CACHE_FORMAT_VERSION = 1

# Media types that may reach us without a duration, so one determined while streaming is applied.
# Radio and audio sources would wrongly become seekable. Tracks always carry a duration and a
# value that ffmpeg estimated would affect crossfade and gapless timing.
PROBED_DURATION_MEDIA_TYPES = (
    MediaType.PODCAST_EPISODE,
    MediaType.AUDIOBOOK,
)

# A forward skip never lands closer than this to the end of the item. The item then finishes on
# its own and the queue advances normally.
SKIP_END_MARGIN = 1

# A player that holds its next item advances on its own when the current one ends. Durations
# are rounded and position reports lag, so an item that changed within this many seconds of the
# point a sleep timer stops at ended there. One that changed earlier was skipped on the device.
SLEEP_TIMER_NATURAL_END_MARGIN = 5

# A player that holds its next item starts it at the end of the current one before any report
# says it got there. A sleep timer that stops at the end of the item stops such a player this many
# seconds before that end.
SLEEP_TIMER_STOP_LEAD = 1.5

# An item no command cut off counts as played to its end once its last reported position is
# this close to its duration: the last report lags the end and is truncated to whole seconds.
PLAYED_TO_END_MARGIN = 2

# A next or previous plays its item at once, unless the one before it was given at most this many
# seconds earlier: a user who steps through the queue. The item then plays once no further one
# came in for the length of the debounce (in seconds).
STEP_BURST_WINDOW = 5
STEP_DEBOUNCE = 1

# A player that got all of the audio of an item and stopped with its last reported position
# this close to the length of the item stopped at its end: reports lag and lengths are rounded.
END_OF_ITEM_MARGIN = 5

# Seconds a player that plays track by track stands at the end of an item before the queue starts
# the next one on it: a skip or stop given at that moment takes the player first, while a longer
# wait only lengthens the gap between the tracks.
TRACK_BY_TRACK_ADVANCE_DELAY = 1

# A player that can replace its next item gets an edit of it about a second later. The next item
# stays in place once it starts within this many seconds, where the edit would come too late.
NEXT_ITEM_REPLACE_MARGIN = 5

# A player counts as having played what a stream sent (a flow stream session or a single item)
# once its position is this close to its end: position reports are not exact down to the last
# audio frame.
PLAYED_OUT_MARGIN = 0.5

# Seconds: a fully streamed flow session reported this close to its start, on an earlier item than
# the queue's, is the player playing it again (Sonos reports 0 s, then fails about 3 s later).
FLOW_STARTED_OVER_POSITION = 5

# Longest wait, in seconds, for a player to go idle once its flow stream ran out of items. It
# keeps playing the audio it buffered, which a held-open stream lets it do for up to the maximum
# lead-out; the extra minute covers its idle report after the connection closes.
FLOW_PLAYOUT_IDLE_TIMEOUT = STREAM_MAX_LEAD_OUT_SECONDS + 60

# A queue restarts a flow stream its player lost at most this many times within the window (in
# seconds), so a player that keeps losing its stream does not restart playback over and over.
LOST_FLOW_RESTART_LIMIT = 3
LOST_FLOW_RESTART_WINDOW = 600

# A queue stops once this many of its items in a row got no audio from their source, so it does
# not run on through its items while a music service or the network is down.
SOURCE_FAILURE_LIMIT = 3
