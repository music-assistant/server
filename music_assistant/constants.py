"""All constants for Music Assistant."""

import json
import os
import pathlib
import re
from copy import deepcopy
from enum import StrEnum
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from typing import Any, Final, cast

from music_assistant_models.config_entries import (
    MULTI_VALUE_SPLITTER,
    ConfigEntry,
    ConfigValueOption,
)
from music_assistant_models.constants import PLAYER_CONTROL_NONE
from music_assistant_models.enums import (
    ChannelLayout,
    ConfigEntryType,
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerFeature,
)
from music_assistant_models.media_items import (
    Audiobook,
    AudioFormat,
    PodcastEpisode,
    Radio,
    SoundEffect,
    Track,
)

APPLICATION_NAME: Final = "Music Assistant"


def _get_own_version() -> str:
    """Return the installed version of Music Assistant."""
    try:
        return pkg_version("music_assistant")
    except PackageNotFoundError:
        return "0.0.0"


MASS_VERSION: Final[str] = _get_own_version()

# User agent that identifies Music Assistant on outgoing HTTP requests
MASS_USER_AGENT: Final[str] = f"{APPLICATION_NAME}/{MASS_VERSION} (https://music-assistant.io)"

# Type alias for items that can be added to playlists
PlaylistPlayableItem = Track | Radio | PodcastEpisode | Audiobook | SoundEffect

# Default number of tracks a music provider may return as a preview sample for a dynamic playlist
DYNAMIC_PLAYLIST_SAMPLE_SIZE: Final[int] = 25

# Corresponding MediaType enum values (must match PlaylistPlayableItem types above)
PLAYLIST_MEDIA_TYPES: Final[tuple[MediaType, ...]] = (
    MediaType.TRACK,
    MediaType.RADIO,
    MediaType.PODCAST_EPISODE,
    MediaType.AUDIOBOOK,
    MediaType.SOUND_EFFECT,
)

# API_SCHEMA_VERSION: bump this when a client that is not bundled with the server (the Home
# Assistant integration, the companion apps, third-party API consumers) gets something new to
# gate on: a new API command, a new or changed parameter on an existing command, a new model
# field the server now sends to clients, or a new remote-access channel label. Do not bump it
# for a model field that nothing sends to clients yet (a models pin bump on its own included),
# a new enum value or error code, a change in what an existing field holds, or a command that
# only the bundled frontend uses: the frontend ships in lockstep with the server and never
# gates on this.
API_SCHEMA_VERSION: Final[int] = 151

# MIN_SCHEMA_VERSION is the minimum API schema version that the current server
# version can work with. Only bump when there are breaking changes to existing
# API commands or models, such as removing fields or changing field types.
# Note that doing so will break compatibility with all clients in the field
# (including Home Assistant) that have not yet been updated to the new API
# schema version, so only bump this when absolutely necessary.
MIN_SCHEMA_VERSION: Final[int] = 28


MASS_LOGGER_NAME: Final[str] = "music_assistant"

# Home Assistant system user
HOMEASSISTANT_SYSTEM_USER: Final[str] = "homeassistant_system"
# Port used by the internal ingress webserver for the HA integration
INGRESS_SERVER_PORT: Final[int] = 8094
# Fixed address of the HA Supervisor on the hassio network, the only legitimate ingress peer
HASSIO_SUPERVISOR_IP: Final[str] = "172.30.32.2"
# Origin of the hosted Music Assistant web app, used for Remote Access
APP_MA_HOST: Final[str] = "https://app.music-assistant.io"

UNKNOWN_ARTIST: Final[str] = "[unknown]"
UNKNOWN_ARTIST_ID_MBID: Final[str] = "125ec42a-7229-4250-afc5-e057484327fe"
VARIOUS_ARTISTS_NAME: Final[str] = "Various Artists"
VARIOUS_ARTISTS_MBID: Final[str] = "89ad4ac3-39f7-470e-963a-56509c546377"


RESOURCES_DIR: Final[pathlib.Path] = (
    pathlib.Path(__file__).parent.resolve().joinpath("helpers/resources")
)
GENRE_ICONS_DIR_NAME: Final[str] = "genres"
GENRE_MAPPING_FILE: Final[pathlib.Path] = RESOURCES_DIR.joinpath(
    GENRE_ICONS_DIR_NAME, "genre_mapping.json"
)
PODCAST_GENRE_MAPPING_FILE: Final[pathlib.Path] = RESOURCES_DIR.joinpath(
    GENRE_ICONS_DIR_NAME, "podcast_genre_mapping.json"
)
AUDIOBOOK_GENRE_MAPPING_FILE: Final[pathlib.Path] = RESOURCES_DIR.joinpath(
    GENRE_ICONS_DIR_NAME, "audiobook_genre_mapping.json"
)

ANNOUNCE_ALERT_FILE: Final[str] = str(RESOURCES_DIR.joinpath("announce.mp3"))
SILENCE_FILE_LONG: Final[str] = str(RESOURCES_DIR.joinpath("silence_long.ogg"))
VARIOUS_ARTISTS_FANART: Final[str] = str(RESOURCES_DIR.joinpath("fallback_fanart.jpeg"))
MASS_LOGO: Final[str] = str(RESOURCES_DIR.joinpath("logo.png"))


# config keys
CONF_ONBOARD_DONE: Final[str] = "onboard_done"
CONF_SERVER_ID: Final[str] = "server_id"
CONF_ENCRYPTION_KEY: Final[str] = "encryption_key"
CONF_ENCRYPTION_KEY_MIGRATED: Final[str] = "encryption_key_migrated"
CONF_APPLE_MUSIC_SYNC_SCHEDULE_MIGRATED: Final[str] = "apple_music_sync_schedule_migrated"
CONF_EMBY_ALBUM_ARTISTS_HEAL_MIGRATED: Final[str] = "emby_album_artists_heal_migrated"
CONF_LIBRARY_SYNC_SCHEDULE_MIGRATED: Final[str] = "library_sync_schedule_migrated"
CONF_LOCAL_FILES_ALBUM_ARTIST_MIGRATED: Final[str] = "local_files_album_artist_migrated"
CONF_LOCAL_FILES_FILE_NAMES_MIGRATED: Final[str] = "local_files_file_names_migrated"
CONF_LOCAL_FILES_FOLDER_NAMES_MIGRATED: Final[str] = "local_files_folder_names_migrated"
CONF_RAUMFELD_ICY_BASIC_MIGRATED: Final[str] = "raumfeld_icy_basic_migrated"
CONF_AIRPLAY_SYNC_ADJUST_SIGN_MIGRATED: Final[str] = "airplay_sync_adjust_sign_migrated"
CONF_SENDSPIN_ONE_OUTPUT_MIGRATED: Final[str] = "sendspin_one_output_migrated"
CONF_CAST_SENDSPIN_STATIC_DELAYS_MIGRATED: Final[str] = "cast_sendspin_static_delays_migrated"
CONF_SMART_FADES_BELOW_RECOMMENDED_MIGRATED: Final[str] = "smart_fades_below_recommended_migrated"
CONF_EMBY_ALBUM_ARTISTS_HEAL_PENDING: Final[str] = "emby_album_artists_heal_pending"
CONF_LIBRARY_SYNC_SCHEDULE_PENDING: Final[str] = "library_sync_schedule_pending"
CONF_RETIRED_LOCAL_AUDIO_CLEANED: Final[str] = "retired_local_audio_cleaned"
CONF_PROVIDER_ACCESS_MIGRATED: Final[str] = "provider_access_migrated"
CONF_AI_DEFAULT_ENGINES_MIGRATED: Final[str] = "ai_default_engines_migrated"
CONF_CROSSFADE_OVERLAY_PLAYBACK_METHOD_MIGRATED: Final[str] = (
    "crossfade_overlay_playback_method_migrated"
)
CONF_BLUESOUND_PLAYBACK_METHOD_MIGRATED: Final[str] = "bluesound_playback_method_migrated"
CONF_PLAYER_SPLIT_SESSION_ONLY: Final[str] = "player_split_session_only"
CONF_PLAYER_SPLIT_TREE: Final[str] = "player_split_tree"
# the rate correction the timeline clock runs on, as measured on this host
CONF_TIMELINE_RATE_PPB: Final[str] = "timeline_rate_ppb"
CONF_DSP_GAINS_MIGRATED: Final[str] = "dsp_gains_migrated"
CONF_DSP_LIMITER_MIGRATED: Final[str] = "dsp_limiter_migrated"
CONF_MISSING_METADATA_SCAN_HOURLY_MIGRATED: Final[str] = "missing_metadata_scan_hourly_migrated"
CONF_STORAGE_FOLDERS: Final[str] = "storage_folders"
# the registered folders that were a mountpoint when they were registered
CONF_STORAGE_FOLDER_MOUNTS: Final[str] = "storage_folder_mounts"
CONF_STORAGE_SHARES: Final[str] = "storage_shares"
CONF_IP_ADDRESS: Final[str] = "ip_address"
CONF_PORT: Final[str] = "port"
CONF_PROVIDERS: Final[str] = "providers"
CONF_PLAYERS: Final[str] = "players"
CONF_PLAYER_PROTOCOLS: Final[str] = "player_protocols"
CONF_PLAYER_QUEUES: Final[str] = "player_queues"
# the stored links of players to their queues: the queue id by player id
CONF_PLAYER_QUEUE_IDS: Final[str] = "player_queue_ids"
CONF_AI: Final[str] = "ai"
CONF_CORE: Final[str] = "core"
CONF_PATH: Final[str] = "path"
CONF_NAME: Final[str] = "name"
CONF_USERNAME: Final[str] = "username"
CONF_PASSWORD: Final[str] = "password"  # noqa: S105 - config key
CONF_VOLUME_NORMALIZATION: Final[str] = "volume_normalization"
CONF_VOLUME_NORMALIZATION_TARGET: Final[str] = "volume_normalization_target"
CONF_PLAYER_DSP: Final[str] = "player_dsp"
CONF_PLAYER_DSP_PRESETS: Final[str] = "player_dsp_presets"
CONF_PLAYER_DSP_IRS: Final[str] = "player_dsp_irs"
# subdirectory under the storage path holding convolution impulse response files
DSP_IRS_DIRNAME: Final[str] = "dsp_irs"
# impulse response ids are lowercased shortuuids, so plain lowercase alphanumerics;
# validating against this keeps a caller-supplied id from escaping the storage dir
DSP_IR_ID_RE: Final = re.compile(r"^[a-z0-9]+$")
# global cache key telling whether the ffmpeg in use has libsoxr
CACHE_ATTR_LIBSOXR_PRESENT: Final[str] = "libsoxr_present"
# subdirectory under the storage path holding user-uploaded custom media item images
CUSTOM_IMAGES_DIRNAME: Final[str] = "custom_images"
CONF_OUTPUT_CHANNELS: Final[str] = "output_channels"
# The layouts a stream of more than two channels plays in, by channel count. They are the
# output channel choices next to stereo, and FFmpeg names the layouts by the same values.
MULTI_CHANNEL_LAYOUTS: Final[dict[int, str]] = {
    6: ChannelLayout.LAYOUT_5_1.value,
    8: ChannelLayout.LAYOUT_7_1.value,
}
# How a stereo or mono source plays in a 5.1 or 7.1 stream.
CONF_STEREO_SOURCES: Final[str] = "stereo_sources"
STEREO_SOURCES_FRONT_SPEAKERS: Final[str] = "front_speakers"
STEREO_SOURCES_ALL_SPEAKERS: Final[str] = "all_speakers"
STEREO_SOURCES_UPMIX: Final[str] = "upmix"
# The formats of local files that are passed through to a player, by PassthroughFormat.format_id.
CONF_PASSTHROUGH_FORMATS: Final[str] = "passthrough_formats"
# How a multi-channel player splits the bass between its subwoofer and its main speakers.
CONF_CROSSOVER_FREQUENCY: Final[str] = "crossover_frequency"
CONF_SUBWOOFER_LEVEL: Final[str] = "subwoofer_level"
CONF_SUBWOOFER_OWN_CROSSOVER: Final[str] = "subwoofer_own_crossover"
CONF_HIGH_PASS_MAIN_SPEAKERS: Final[str] = "high_pass_main_speakers"  # noqa: S105 - config key
# the crossover frequencies (Hz) a player offers
CROSSOVER_FREQUENCIES: Final = range(40, 201, 10)
DEFAULT_CROSSOVER_FREQUENCY: Final[int] = 80
DEFAULT_SUBWOOFER_LEVEL: Final[int] = 0
DEFAULT_SUBWOOFER_OWN_CROSSOVER: Final[bool] = False
DEFAULT_HIGH_PASS_MAIN_SPEAKERS: Final[bool] = True
# Whether a 5.1 or 7.1 player plays the bass of its main speakers on its LFE channel.
CONF_BASS_MANAGEMENT: Final[str] = "bass_management"
CONF_PLAYBACK_METHOD: Final[str] = "playback_method"
CONF_LOG_LEVEL: Final[str] = "log_level"
CONF_HIDE_GROUP_CHILDS: Final[str] = "hide_group_childs"
CONF_CROSSFADE_DURATION: Final[str] = "crossfade_duration"
CONF_BIND_IP: Final[str] = "bind_ip"
CONF_BIND_PORT: Final[str] = "bind_port"
CONF_PUBLISH_IP: Final[str] = "publish_ip"
WILDCARD_BIND_IPS: Final[tuple[str, ...]] = ("0.0.0.0", "::")  # noqa: S104 - the wildcard addresses themselves
CONF_AUTO_PLAY: Final[str] = "auto_play"
CONF_IDLE_POWER_OFF: Final[str] = "idle_power_off"
CONF_POWER_CONTROL_CUTS_POWER: Final[str] = "power_control_cuts_power"
CONF_POWER_ON_STARTUP_TIME: Final[str] = "power_on_startup_time"
CONF_PLAY_MEDIA_OVERRIDES_GROUP: Final[str] = "play_media_overrides_group"
CONF_GROUP_MEMBERS: Final[str] = "group_members"
CONF_DYNAMIC_GROUP_MEMBERS: Final[str] = "dynamic_members"
CONF_HIDE_IN_UI: Final[str] = "hide_in_ui"
CONF_EXPOSE_PLAYER_TO_HA: Final[str] = "expose_player_to_ha"
CONF_SYNC_ADJUST: Final[str] = "sync_adjust"
CONF_TTS_PRE_ANNOUNCE: Final[str] = "tts_pre_announce"
CONF_ANNOUNCE_VOLUME_STRATEGY: Final[str] = "announce_volume_strategy"
CONF_ANNOUNCE_VOLUME: Final[str] = "announce_volume"
CONF_ANNOUNCE_VOLUME_MIN: Final[str] = "announce_volume_min"
CONF_ANNOUNCE_VOLUME_MAX: Final[str] = "announce_volume_max"
CONF_PRE_ANNOUNCE_CHIME_URL: Final[str] = "pre_announcement_chime_url"
CONF_ANNOUNCE_TTS_ENGINE: Final[str] = "announce_tts_engine"
# the default engine of each kind, stored by the AI core module
CONF_DEFAULT_TEXT_ENGINE: Final[str] = "text_engine"
CONF_DEFAULT_SPEECH_ENGINE: Final[str] = "speech_engine"
CONF_DEFAULT_IMAGE_ENGINE: Final[str] = "image_engine"
CONF_ICON: Final[str] = "icon"
CONF_LANGUAGE: Final[str] = "language"
CONF_SAMPLE_RATES: Final[str] = "sample_rates"
CONF_BYPASS_NORMALIZATION_RADIO: Final[str] = "bypass_normalization_radio"
CONF_ENABLE_ICY_METADATA: Final[str] = "enable_icy_metadata"
CONF_VOLUME_NORMALIZATION_RADIO: Final[str] = "volume_normalization_radio"
CONF_VOLUME_NORMALIZATION_TRACKS: Final[str] = "volume_normalization_tracks"
CONF_VOLUME_NORMALIZATION_FIXED_GAIN_RADIO: Final[str] = "volume_normalization_fixed_gain_radio"
CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS: Final[str] = "volume_normalization_fixed_gain_tracks"
CONF_POWER_CONTROL: Final[str] = "power_control"
CONF_VOLUME_CONTROL: Final[str] = "volume_control"
CONF_VOLUME_STEP: Final[str] = "volume_step"
CONF_MUTE_CONTROL: Final[str] = "mute_control"
CONF_MIN_VOLUME: Final[str] = "min_volume"
CONF_MAX_VOLUME: Final[str] = "max_volume"
CONF_SMOOTH_VOLUME: Final[str] = "smooth_volume"
CONF_PREFERRED_OUTPUT_PROTOCOL: Final[str] = "preferred_output_protocol"
CONF_ALLOW_AUDIO_ANALYSIS: Final[str] = "allow_audio_analysis"
CONF_LEGACY_IDS: Final[str] = "legacy_ids"  # ids a player is also known under
# the player the user took a protocol off, which it is not merged back into by itself
CONF_UNLINKED_FROM: Final[str] = "unlinked_from"
CONF_LAST_SEEN: Final[str] = "last_seen"  # when a player last had an available protocol
# a player that only exists while its device is connected (a browser tab, an app)
CONF_SESSION_ONLY: Final[str] = "session_only"
# the device info a player last published, for when none of its protocols is attached
CONF_DEVICE_INFO: Final[str] = "device_info"
# the defaults the own protocol of a player last gave it, for when that is not attached
CONF_PROTOCOL_DEFAULTS: Final[str] = "protocol_defaults"
# the identifiers a player from before the protocols kept their own stored for its device
CONF_DEVICE_IDENTIFIERS: Final[str] = "device_identifiers"
# the identifiers a protocol reported for its device, as [type, value] pairs
CONF_PROTOCOL_IDENTIFIERS: Final[str] = "identifiers"
# the ZONE identifier of the main zone of a chassis, where its protocols that report no
# zone (AirPlay, DLNA, ...) play
MAIN_ZONE: Final[str] = "main"
# the moment a player was created, as a nanosecond timestamp so players created in
# the same second still order
CONF_CREATED_AT: Final[str] = "created_at"
CONF_UNDERLYING_PLAYER_ID: Final[str] = (
    "underlying_player_id"  # protocol this (bridge) protocol is derived from
)
# Translation key of the warning a provider stores on a protocol it considers
# experimental. Its presence also makes the output's enable entry default to disabled;
# a stored enabled state still wins, so the provider persists that one itself.
CONF_PROTOCOL_EXPERIMENTAL_NOTE: Final[str] = "protocol_experimental_note"
# Marker a provider stores on a protocol it switched off itself as its default. Without
# it a protocol that is switched off was switched off by the user.
CONF_PROTOCOL_OFF_BY_DEFAULT: Final[str] = "protocol_off_by_default"
CONF_CACHED_ARP_MAC: Final[str] = "cached_arp_mac"  # cached ARP-resolved MAC for fast restart
CONF_REPORTED_MAC: Final[str] = "reported_mac"  # original MAC reported by provider (before ARP)
CONF_PLAYBACK_QUALITY: Final[str] = "playback_quality"
CONF_LIVE_SOURCE_PLAYBACK_QUALITY: Final[str] = "live_source_playback_quality"
CONF_RADIO_PLAYBACK_QUALITY: Final[str] = "radio_playback_quality"
CONF_ALLOW_AUDIO_CACHE: Final[str] = "allow_audio_cache"
CONF_SMART_FADES_MODE: Final[str] = "smart_fades_mode"  # legacy; consumed by one-time migration
CONF_CROSSFADE_MODE: Final[str] = "crossfade_mode"
CONF_SMART_CROSSFADE_STYLE: Final[str] = "smart_crossfade_style"
CONF_SOCKS_URL: Final[str] = "socks_url"
CONF_USE_SSL: Final[str] = "use_ssl"
CONF_VERIFY_SSL: Final[str] = "verify_ssl"
CONF_SSL_FINGERPRINT: Final[str] = "ssl_fingerprint"
CONF_ENABLED: Final[str] = "enabled"
CONF_PROTOCOL_KEY_SPLITTER: Final[str] = "||protocol||"
CONF_PROTOCOL_CATEGORY_PREFIX: Final[str] = "protocol"
CONF_PLUGIN_KEY_SPLITTER: Final[str] = "||plugin||"
CONF_DEFAULT_PROVIDERS_SETUP: Final[str] = "default_providers_setup"
CONF_ANALYSIS_SPEED: Final[str] = "analysis_speed"
CONF_TAKE_OVER_PLAYBACK: Final[str] = "take_over_playback"

# Tri-state option VALUES for per-queue settings that can follow the global (queue controller)
# default. "global" resolves to the queue-controller value (like the log_level "GLOBAL" pattern);
# "enabled"/"disabled" force the setting on/off for that queue. (Distinct from the CONF_ENABLED key.)
CONF_VALUE_GLOBAL: Final[str] = "global"
CONF_VALUE_ENABLED: Final[str] = "enabled"
CONF_VALUE_DISABLED: Final[str] = "disabled"

# Sentinel option VALUE for network settings that are resolved at runtime when not explicitly
# set (e.g. streams publish_ip / webserver base_url resolve to the server's primary IP at
# startup), keeping the config entry defaults static/deterministic.
CONF_VALUE_AUTO: Final[str] = "auto"
# bind_ip of the streams controller: every network, those of containers, VMs and VPNs included
CONF_VALUE_ALL_NETWORKS: Final[str] = "all"


def _default_background_scan_concurrency() -> int:
    # At most 2 tracks at once even on big machines; only the Fast analysis speed goes higher.
    cpu_count = os.process_cpu_count() or os.cpu_count() or 4
    if cpu_count >= 4:
        return 2
    return 1


# config default values
DEFAULT_HOST: Final[str] = "0.0.0.0"  # noqa: S104 - listen on all interfaces by default
DEFAULT_BACKGROUND_SCAN_CONCURRENCY: Final[int] = _default_background_scan_concurrency()


# common db tables
DB_TABLE_MEDIA_PROGRESS: Final[str] = "media_progress"
DB_TABLE_PLAY_HISTORY: Final[str] = "play_history"
DB_TABLE_LISTENING_SESSIONS: Final[str] = "listening_sessions"
DB_TABLE_LEGACY_PLAYLOG: Final[str] = "playlog"
DB_TABLE_ARTISTS: Final[str] = "artists"
DB_TABLE_ALBUMS: Final[str] = "albums"
DB_TABLE_TRACKS: Final[str] = "tracks"
DB_TABLE_PLAYLISTS: Final[str] = "playlists"
DB_TABLE_RADIOS: Final[str] = "radios"
DB_TABLE_AUDIOBOOKS: Final[str] = "audiobooks"
DB_TABLE_PODCASTS: Final[str] = "podcasts"
DB_TABLE_CACHE: Final[str] = "cache"
DB_TABLE_SETTINGS: Final[str] = "settings"
DB_TABLE_THUMBS: Final[str] = "thumbnails"
DB_TABLE_PROVIDER_MAPPINGS: Final[str] = "provider_mappings"
DB_TABLE_EXTERNAL_ID_LOOKUP: Final[str] = "external_id_lookup"
DB_TABLE_ALBUM_TRACKS: Final[str] = "album_tracks"
DB_TABLE_TRACK_ARTISTS: Final[str] = "track_artists"
DB_TABLE_ALBUM_ARTISTS: Final[str] = "album_artists"
DB_TABLE_AUDIOBOOK_ARTISTS: Final[str] = "audiobook_artists"
DB_TABLE_BOOKMARKS: Final[str] = "bookmarks"
DB_TABLE_LOUDNESS_MEASUREMENTS: Final[str] = "loudness_measurements"
DB_TABLE_AUDIO_ANALYSIS: Final[str] = "audio_analysis"
DB_TABLE_AUDIO_ANALYSIS_FAILURES: Final[str] = "audio_analysis_failures"
DB_TABLE_GENRES: Final[str] = "genres"
DB_TABLE_GENRE_MEDIA_ITEM_MAPPING: Final[str] = "genre_media_item_mapping"
DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION: Final[str] = "genre_media_item_exclusion"
DB_TABLE_FAVORITES: Final[str] = "favorites"
DB_TABLE_STATISTICS_HIDDEN_TRACKS: Final[str] = "statistics_hidden_tracks"

# all media item tables, each of which has a search_name column
# backed by a {table}_fts FTS5 index table
MEDIA_ITEM_DB_TABLES: Final[tuple[str, ...]] = (
    DB_TABLE_ARTISTS,
    DB_TABLE_ALBUMS,
    DB_TABLE_TRACKS,
    DB_TABLE_PLAYLISTS,
    DB_TABLE_RADIOS,
    DB_TABLE_AUDIOBOOKS,
    DB_TABLE_PODCASTS,
    DB_TABLE_GENRES,
)

# Min fraction of a database file reclaimable before a startup VACUUM is worth running.
VACUUM_MIN_RECLAIM_RATIO: Final[float] = 0.2

# Loudness measurements at or below this value are considered unreliable:
# ebur128 reports ~-70 LUFS when it receives near-silence or very little
# audio (e.g. when a stream was cancelled early).
LOUDNESS_MEASUREMENT_MIN_LUFS: Final[float] = -50.0


def load_genre_mapping(mapping_file: pathlib.Path) -> list[dict[str, Any]]:
    """
    Load a default genre mapping from a JSON file.

    :param mapping_file: Path to the genre mapping JSON file (music / podcast / audiobook).
    :return: List of genre mapping dictionaries with 'genre' and 'aliases' keys.
    :raises FileNotFoundError: If the mapping file is missing.
    :raises ValueError: If JSON is malformed or missing required fields.
    """
    try:
        content = mapping_file.read_text(encoding="utf-8")
        data = json.loads(content)
    except FileNotFoundError as err:
        msg = f"Genre mapping file not found: {mapping_file}"
        raise FileNotFoundError(msg) from err
    except json.JSONDecodeError as err:
        msg = f"Invalid JSON in genre mapping file: {mapping_file}"
        raise ValueError(msg) from err

    if not isinstance(data, list):
        msg = f"Genre mapping must be a list, got {type(data).__name__}"
        raise TypeError(msg)

    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            msg = f"Genre mapping entry {idx} must be a dict, got {type(entry).__name__}"
            raise TypeError(msg)
        if "genre" not in entry:
            msg = f"Genre mapping entry {idx} missing required field 'genre'"
            raise ValueError(msg)
        if "aliases" not in entry:
            msg = f"Genre mapping entry {idx} missing required field 'aliases'"
            raise ValueError(msg)

    return cast("list[dict[str, Any]]", data)


DEFAULT_GENRE_MAPPING: Final[list[dict[str, Any]]] = load_genre_mapping(GENRE_MAPPING_FILE)
DEFAULT_PODCAST_GENRE_MAPPING: Final[list[dict[str, Any]]] = load_genre_mapping(
    PODCAST_GENRE_MAPPING_FILE
)
DEFAULT_AUDIOBOOK_GENRE_MAPPING: Final[list[dict[str, Any]]] = load_genre_mapping(
    AUDIOBOOK_GENRE_MAPPING_FILE
)
DEFAULT_GENRES: Final[tuple[str, ...]] = tuple(entry["genre"] for entry in DEFAULT_GENRE_MAPPING)

# fallback genre for a podcast or audiobook whose provider has no categories of its own
DEFAULT_AUDIOBOOK_PODCAST_GENRE: Final[str] = "Spoken Word"


# all other
MASS_LOGO_ONLINE: Final[str] = (
    "https://raw.githubusercontent.com/music-assistant/server/refs/heads/dev/music_assistant/logo.png"
)
ENCRYPT_SUFFIX = "_encrypted_"
CONFIGURABLE_CORE_CONTROLLERS = (
    "discovery",
    "streams",
    "webserver",
    "players",
    "metadata",
    "cache",
    "music",
    "player_queues",
    "tasks",
    "statistics",
    "ai",
)
VERBOSE_LOG_LEVEL: Final[int] = 5
PROVIDER_LOAD_CONCURRENCY = 8
# the error code recorded for a provider load that failed with an error that is not a
# MusicAssistantError, which is a bug rather than a handled condition
UNHANDLED_PROVIDER_ERROR_CODE: Final = 999
PROVIDERS_WITH_SHAREABLE_URLS = ("spotify", "qobuz", "apple_music", "deezer")
# the provider of an item known only by an external id, which is looked up on the music
# providers when it is opened or played; its item id is built by external_item_id()
EXTERNAL_ID_PROVIDER: Final[str] = "external"
# The music sources that read the user's own files. Background audio analysis is deliberately
# limited to these: pulling a streaming service's catalogue for audio nobody asked to hear is
# not something we do. Keep it that way.
FILESYSTEM_PROVIDER_DOMAINS: Final[tuple[str, ...]] = ("filesystem_local",)


####### REUSABLE CONFIG ENTRIES #######

CONF_ENTRY_LOG_LEVEL = ConfigEntry(
    key=CONF_LOG_LEVEL,
    type=ConfigEntryType.STRING,
    options=[
        ConfigValueOption("GLOBAL"),
        ConfigValueOption("INFO"),
        ConfigValueOption("WARNING"),
        ConfigValueOption("ERROR"),
        ConfigValueOption("DEBUG"),
        ConfigValueOption("VERBOSE"),
    ],
    default_value="GLOBAL",
    advanced=True,
    requires_reload=False,  # applied dynamically via _set_logger()
)

CONF_MAX_CONCURRENT_TASKS = "max_concurrent_tasks"
CONF_ENTRY_MAX_CONCURRENT_TASKS = ConfigEntry(
    key=CONF_MAX_CONCURRENT_TASKS,
    type=ConfigEntryType.INTEGER,
    range=(1, 10),
    default_value=2,
    requires_reload=False,
)

DEFAULT_PROVIDER_CONFIG_ENTRIES = (CONF_ENTRY_LOG_LEVEL,)
DEFAULT_CORE_CONFIG_ENTRIES = (CONF_ENTRY_LOG_LEVEL,)


class PlaybackMethod(StrEnum):
    """How a player plays the tracks of a queue, the value of the playback method setting."""

    # each track on its own, started by Music Assistant when the previous one ended
    TRACK_BY_TRACK = "track_by_track"
    # each track on its own, the next one handed to the player ahead of time
    PLAYER_QUEUE = "player_queue"
    # the whole queue as one stream (flow mode)
    CONTINUOUS = "continuous"


class SmartCrossfadeStyle(StrEnum):
    """How smart crossfade mixes two tracks, the value of the smart crossfade style setting."""

    # the transition that suits both tracks, planned from their analysis
    AUTOMATIC = "automatic"
    # the next track starts where the playing one winds down
    RADIO = "radio"


class IcyMetadata(StrEnum):
    """What track info goes out inside an endless stream, the value of the ICY metadata setting."""

    DISABLED = "disabled"
    # the title and artist
    BASIC = "basic"
    # the title and artist, and the url of the cover art
    FULL = "full"


# some reusable player config entries

CONF_ENTRY_AUTO_PLAY = ConfigEntry(
    key=CONF_AUTO_PLAY,
    type=ConfigEntryType.BOOLEAN,
    default_value=False,
    depends_on=CONF_POWER_CONTROL,
    depends_on_value_not="none",
    category="player_controls",
)

CONF_ENTRY_IDLE_POWER_OFF = ConfigEntry(
    key=CONF_IDLE_POWER_OFF,
    type=ConfigEntryType.INTEGER,
    default_value=0,
    range=(0, 1440),
    depends_on=CONF_POWER_CONTROL,
    depends_on_value_not="none",
    category="player_controls",
)

CONF_ENTRY_POWER_CONTROL_CUTS_POWER = ConfigEntry(
    key=CONF_POWER_CONTROL_CUTS_POWER,
    type=ConfigEntryType.BOOLEAN,
    default_value=False,
    category="player_controls",
)

# The start-up time (in seconds) of a player whose power control cuts its power: what a
# player gets unless the user sets it, and the shortest and longest that can be set.
DEFAULT_POWER_ON_STARTUP_TIME: Final[int] = 30
POWER_ON_STARTUP_TIME_RANGE: Final[tuple[int, int]] = (5, 300)

CONF_ENTRY_POWER_ON_STARTUP_TIME = ConfigEntry(
    key=CONF_POWER_ON_STARTUP_TIME,
    type=ConfigEntryType.INTEGER,
    default_value=DEFAULT_POWER_ON_STARTUP_TIME,
    range=POWER_ON_STARTUP_TIME_RANGE,
    depends_on=CONF_POWER_CONTROL_CUTS_POWER,
    category="player_controls",
    advanced=True,
)

CONF_ENTRY_PLAY_MEDIA_OVERRIDES_GROUP = ConfigEntry(
    key=CONF_PLAY_MEDIA_OVERRIDES_GROUP,
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="generic",
    advanced=False,
)

CONF_ENTRY_MIN_VOLUME = ConfigEntry(
    key=CONF_MIN_VOLUME,
    type=ConfigEntryType.INTEGER,
    range=(0, 100),
    default_value=0,
    category="player_controls",
    advanced=True,
    depends_on=CONF_VOLUME_CONTROL,
    depends_on_value_not=PLAYER_CONTROL_NONE,
)

CONF_ENTRY_MAX_VOLUME = ConfigEntry(
    key=CONF_MAX_VOLUME,
    type=ConfigEntryType.INTEGER,
    range=(0, 100),
    default_value=100,
    category="player_controls",
    advanced=True,
    depends_on=CONF_VOLUME_CONTROL,
    depends_on_value_not=PLAYER_CONTROL_NONE,
)

CONF_ENTRY_SMOOTH_VOLUME = ConfigEntry(
    key=CONF_SMOOTH_VOLUME,
    type=ConfigEntryType.BOOLEAN,
    default_value=False,
    category="player_controls",
    depends_on=CONF_VOLUME_CONTROL,
    depends_on_value_not=PLAYER_CONTROL_NONE,
)

CONF_ENTRY_OUTPUT_CHANNELS = ConfigEntry(
    key=CONF_OUTPUT_CHANNELS,
    type=ConfigEntryType.STRING,
    options=[
        ConfigValueOption("stereo"),
        ConfigValueOption("left"),
        ConfigValueOption("right"),
        ConfigValueOption("mono"),
    ],
    default_value="stereo",
    category="protocol_generic",
    advanced=True,
    requires_reload=True,
)

CONF_ENTRY_STEREO_SOURCES = ConfigEntry(
    key=CONF_STEREO_SOURCES,
    type=ConfigEntryType.STRING,
    options=[
        ConfigValueOption(STEREO_SOURCES_FRONT_SPEAKERS),
        ConfigValueOption(STEREO_SOURCES_ALL_SPEAKERS),
        ConfigValueOption(STEREO_SOURCES_UPMIX),
    ],
    default_value=STEREO_SOURCES_FRONT_SPEAKERS,
    category="protocol_generic",
    # one value only can be named: left, right and mono enable it too, where it does nothing
    depends_on=CONF_OUTPUT_CHANNELS,
    depends_on_value_not="stereo",
    requires_reload=True,
)

CONF_ENTRY_BASS_MANAGEMENT = ConfigEntry(
    key=CONF_BASS_MANAGEMENT,
    type=ConfigEntryType.BOOLEAN,
    default_value=False,
    category="protocol_generic",
    # one value only can be named: left, right and mono enable it too, where it does nothing
    depends_on=CONF_OUTPUT_CHANNELS,
    depends_on_value_not="stereo",
    requires_reload=True,
)

CONF_ENTRY_BASS_MANAGEMENT_FREQUENCY = ConfigEntry(
    key=CONF_CROSSOVER_FREQUENCY,
    type=ConfigEntryType.INTEGER,
    options=[
        ConfigValueOption(frequency, title=f"{frequency} Hz") for frequency in CROSSOVER_FREQUENCIES
    ],
    default_value=DEFAULT_CROSSOVER_FREQUENCY,
    category="protocol_generic",
    depends_on=CONF_BASS_MANAGEMENT,
    requires_reload=True,
    # a provider has texts of its own under this key, for its multi-channel players
    translation_key="bass_management_frequency",
)

CONF_ENTRY_VOLUME_NORMALIZATION_TARGET = ConfigEntry(
    key=CONF_VOLUME_NORMALIZATION_TARGET,
    type=ConfigEntryType.INTEGER,
    range=(-30, -5),
    default_value=-14,
    category="volume_normalization",
    advanced=True,
    requires_reload=True,
)

# Note: the crossfade_mode select entry (standard/smart) is built dynamically in the config
# controller because its options and default depend on smart fades availability.

# Minimum overlap worth blending; below this the tail plays out and the boundary
# is a hard cut. The configured mode picks the fade, this only decides whether a
# boundary can carry one at all. It is also the shortest duration the crossfade
# duration setting offers.
MIN_CROSSFADE_DURATION: Final[int] = 3

# Crossfade duration is a global-only (queue controller) setting; it is read fresh per stream, so a
# change applies on the next track (no reload needed — a reload of the queues core is disruptive).
CONF_ENTRY_CROSSFADE_DURATION = ConfigEntry(
    key=CONF_CROSSFADE_DURATION,
    type=ConfigEntryType.INTEGER,
    range=(MIN_CROSSFADE_DURATION, 15),
    default_value=8,
    category="crossfade",
    depends_on=CONF_CROSSFADE_MODE,
    depends_on_value=CrossfadeMode.STANDARD_CROSSFADE,
)


class AnalysisSpeed(StrEnum):
    """How fast the background scan of the audio analysis works."""

    SLOW = "slow"
    BALANCED = "balanced"
    FAST = "fast"


class PlaybackQuality(StrEnum):
    """The quality level a player is streamed in, the value of the playback quality setting."""

    LOSSLESS_UNCOMPRESSED = "lossless_uncompressed"
    LOSSLESS_COMPRESSED = "lossless_compressed"
    COMPRESSED = "compressed"

    @classmethod
    def from_codec(cls, codec: ContentType) -> PlaybackQuality:
        """
        Return the quality level a codec belongs to.

        :param codec: The codec to classify.
        """
        if codec == ContentType.WAV or codec.is_pcm():
            return cls.LOSSLESS_UNCOMPRESSED
        if codec.is_lossless():
            return cls.LOSSLESS_COMPRESSED
        return cls.COMPRESSED


# the choices the playback quality settings for radio and live sources offer besides a level
SAME_AS_PLAYBACK_QUALITY: Final[str] = "same_as_playback_quality"
FOLLOW_THE_STATION: Final[str] = "follow_station"


CONF_ENTRY_SYNC_ADJUST = ConfigEntry(
    key=CONF_SYNC_ADJUST,
    type=ConfigEntryType.INTEGER,
    range=(-500, 500),
    default_value=0,
    category="protocol_generic",
    advanced=True,
    requires_reload=True,
)


CONF_ENTRY_TTS_PRE_ANNOUNCE = ConfigEntry(
    key=CONF_TTS_PRE_ANNOUNCE,
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="announcements",
)


CONF_ENTRY_ANNOUNCE_VOLUME_STRATEGY = ConfigEntry(
    key=CONF_ANNOUNCE_VOLUME_STRATEGY,
    type=ConfigEntryType.STRING,
    options=[
        ConfigValueOption("absolute"),
        ConfigValueOption("relative"),
        ConfigValueOption("percentual"),
        ConfigValueOption("none"),
    ],
    default_value="percentual",
    category="announcements",
    advanced=True,
)

CONF_ENTRY_ANNOUNCE_VOLUME = ConfigEntry(
    key=CONF_ANNOUNCE_VOLUME,
    type=ConfigEntryType.INTEGER,
    default_value=85,
    category="announcements",
    advanced=True,
    depends_on=CONF_ANNOUNCE_VOLUME_STRATEGY,
    depends_on_value_not="none",
)

CONF_ENTRY_ANNOUNCE_VOLUME_MIN = ConfigEntry(
    key=CONF_ANNOUNCE_VOLUME_MIN,
    type=ConfigEntryType.INTEGER,
    default_value=15,
    category="announcements",
    advanced=True,
)

CONF_ENTRY_ANNOUNCE_VOLUME_MAX = ConfigEntry(
    key=CONF_ANNOUNCE_VOLUME_MAX,
    type=ConfigEntryType.INTEGER,
    default_value=75,
    category="announcements",
    advanced=True,
)


CONF_ENTRY_SAMPLE_RATES = ConfigEntry(
    key=CONF_SAMPLE_RATES,
    type=ConfigEntryType.SPLITTED_STRING,
    multi_value=True,
    options=[
        ConfigValueOption(f"44100{MULTI_VALUE_SPLITTER}16"),
        ConfigValueOption(f"44100{MULTI_VALUE_SPLITTER}24"),
        ConfigValueOption(f"48000{MULTI_VALUE_SPLITTER}16"),
        ConfigValueOption(f"48000{MULTI_VALUE_SPLITTER}24"),
        ConfigValueOption(f"88200{MULTI_VALUE_SPLITTER}16"),
        ConfigValueOption(f"88200{MULTI_VALUE_SPLITTER}24"),
        ConfigValueOption(f"96000{MULTI_VALUE_SPLITTER}16"),
        ConfigValueOption(f"96000{MULTI_VALUE_SPLITTER}24"),
        ConfigValueOption(f"176400{MULTI_VALUE_SPLITTER}16"),
        ConfigValueOption(f"176400{MULTI_VALUE_SPLITTER}24"),
        ConfigValueOption(f"192000{MULTI_VALUE_SPLITTER}16"),
        ConfigValueOption(f"192000{MULTI_VALUE_SPLITTER}24"),
        ConfigValueOption(f"352800{MULTI_VALUE_SPLITTER}16"),
        ConfigValueOption(f"352800{MULTI_VALUE_SPLITTER}24"),
        ConfigValueOption(f"384000{MULTI_VALUE_SPLITTER}16"),
        ConfigValueOption(f"384000{MULTI_VALUE_SPLITTER}24"),
    ],
    default_value=[f"44100{MULTI_VALUE_SPLITTER}16", f"48000{MULTI_VALUE_SPLITTER}16"],
    required=True,
    category="protocol_generic",
    advanced=True,
    requires_reload=True,
)


CONF_ENTRY_ENABLE_ICY_METADATA = ConfigEntry(
    key=CONF_ENABLE_ICY_METADATA,
    type=ConfigEntryType.STRING,
    options=[ConfigValueOption(option.value) for option in IcyMetadata],
    default_value=IcyMetadata.DISABLED.value,
    category="protocol_generic",
    advanced=True,
    requires_reload=True,
)

# only used by community providers, a provider in the server sets default_icy_metadata to None
CONF_ENTRY_ENABLE_ICY_METADATA_HIDDEN = ConfigEntry.from_dict(
    {**CONF_ENTRY_ENABLE_ICY_METADATA.to_dict(), "hidden": True}
)

CONF_ENTRY_CROSSFADE_DIFFERENT_SAMPLE_RATES = ConfigEntry(
    key="crossfade_different_sample_rates",
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="protocol_generic",
    advanced=True,
    requires_reload=True,
    depends_on=CONF_PLAYBACK_METHOD,
    # the player queue is the one playback method that mixes item streams into each other
    depends_on_value=PlaybackMethod.PLAYER_QUEUE,
)

CONF_ENTRY_WARN_PREVIEW = ConfigEntry(
    key="preview_note",
    type=ConfigEntryType.ALERT,
    required=False,
)

CONF_ENTRY_UNOFFICIAL_PROVIDER = ConfigEntry(
    key="unofficial_provider_note",
    type=ConfigEntryType.ALERT,
    required=False,
)

CONF_ENTRY_MANUAL_DISCOVERY_IPS = ConfigEntry(
    key="manual_discovery_ip_addresses",
    type=ConfigEntryType.STRING,
    advanced=True,
    default_value=[],
    required=False,
    multi_value=True,
)

CONF_ENTRY_TAKE_OVER_PLAYBACK = ConfigEntry(
    key=CONF_TAKE_OVER_PLAYBACK,
    type=ConfigEntryType.BOOLEAN,
    default_value=False,
)

CONF_ENTRY_LIBRARY_SYNC_ARTISTS = ConfigEntry(
    key="library_sync_artists",
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="sync_options",
)


CONF_ENTRY_LIBRARY_SYNC_ALBUMS = ConfigEntry(
    key="library_sync_albums",
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="sync_options",
)
CONF_ENTRY_LIBRARY_SYNC_TRACKS = ConfigEntry(
    key="library_sync_tracks",
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="sync_options",
)
CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS = ConfigEntry(
    key="library_sync_playlists",
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="sync_options",
)
CONF_ENTRY_LIBRARY_SYNC_PODCASTS = ConfigEntry(
    key="library_sync_podcasts",
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="sync_options",
)
CONF_ENTRY_LIBRARY_SYNC_AUDIOBOOKS = ConfigEntry(
    key="library_sync_audiobooks",
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="sync_options",
)
CONF_ENTRY_LIBRARY_SYNC_RADIOS = ConfigEntry(
    key="library_sync_radios",
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="sync_options",
)
CONF_ENTRY_LIBRARY_SYNC_ALBUM_TRACKS = ConfigEntry(
    key="library_sync_album_tracks",
    type=ConfigEntryType.BOOLEAN,
    default_value=False,
    category="sync_options",
)
CONF_ENTRY_LIBRARY_SYNC_PLAYLIST_TRACKS = ConfigEntry(
    key="library_sync_playlist_tracks",
    type=ConfigEntryType.STRING,
    default_value=[],
    category="sync_options",
    multi_value=True,
)

CONF_ENTRY_LIBRARY_SYNC_BACK = ConfigEntry(
    key="library_sync_back",
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="sync_options",
)

CONF_ENTRY_LIBRARY_SYNC_DELETIONS = ConfigEntry(
    key="library_sync_deletions",
    type=ConfigEntryType.BOOLEAN,
    default_value=True,
    category="sync_options",
    advanced=True,
)

CONF_ENTRY_PLAYER_ICON = ConfigEntry(
    key=CONF_ICON,
    type=ConfigEntryType.ICON,
    default_value="speaker",
    category="generic",
)

CONF_ENTRY_PLAYER_ICON_GROUP = ConfigEntry.from_dict(
    {**CONF_ENTRY_PLAYER_ICON.to_dict(), "default_value": "speakers"}
)


def create_sample_rates_config_entry(
    supported_sample_rates: list[int] | None = None,
    supported_bit_depths: list[int] | None = None,
    hidden: bool = False,
    max_sample_rate: int | None = None,
    max_bit_depth: int | None = None,
    safe_max_sample_rate: int = 48000,
    safe_max_bit_depth: int = 16,
) -> ConfigEntry:
    """Create sample rates config entry based on player specific helpers."""
    assert CONF_ENTRY_SAMPLE_RATES.options
    # if no supported sample rates are defined, we apply the default 44100 as only option
    if not supported_sample_rates and max_sample_rate is None:
        supported_sample_rates = [44100]
    if not supported_bit_depths and max_bit_depth is None:
        supported_bit_depths = [16]
    final_supported_sample_rates = supported_sample_rates or []
    final_supported_bit_depths = supported_bit_depths or []
    conf_entry = deepcopy(CONF_ENTRY_SAMPLE_RATES)
    conf_entry.hidden = hidden
    options: list[ConfigValueOption] = []
    default_value: list[str] = []

    for option in CONF_ENTRY_SAMPLE_RATES.options:
        option_value = cast("str", option.value)
        sample_rate_str, bit_depth_str = option_value.split(MULTI_VALUE_SPLITTER, 1)
        sample_rate = int(sample_rate_str)
        bit_depth = int(bit_depth_str)
        # if no supported sample rates are defined, we accept all within max_sample_rate
        if not supported_sample_rates and max_sample_rate and sample_rate <= max_sample_rate:
            final_supported_sample_rates.append(sample_rate)
        if not supported_bit_depths and max_bit_depth and bit_depth <= max_bit_depth:
            final_supported_bit_depths.append(bit_depth)

        if sample_rate not in final_supported_sample_rates:
            continue
        if bit_depth not in final_supported_bit_depths:
            continue
        options.append(option)
        if sample_rate <= safe_max_sample_rate and bit_depth <= safe_max_bit_depth:
            default_value.append(option_value)
    conf_entry.options = options
    conf_entry.default_value = default_value
    return conf_entry


DEFAULT_STREAM_HEADERS = {
    "Server": APPLICATION_NAME,
    "transferMode.dlna.org": "Streaming",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Connection": "close",
    "icy-name": APPLICATION_NAME,
}

# DLNA contentFeatures header values for different stream types.
# ORG_OP=00: no time-seek, no byte-seek (we encode on-the-fly, unknown size).
# ORG_OP=01: byte-seek, for a track that is served as a file.
# ORG_FLAGS bit layout (hex, first 8 chars of 32-char field):
#   bit 31 (0x80000000): Sender Paced - server controls data rate
#   bit 24 (0x01000000): Streaming Transfer Mode
#   bit 22 (0x00400000): Background Transfer Mode
#   bit 21 (0x00200000): HTTP Connection Stalling permitted
#   bit 20 (0x00100000): DLNA V1.5
#
# Bufferable streams (tracks, flow mode): player may buffer aggressively.
# Flags: 0x01700000 = Streaming + Background + Connection Stalling + V1.5
DLNA_CONTENT_FEATURES = "DLNA.ORG_OP=00;DLNA.ORG_FLAGS=01700000000000000000000000000000"
DLNA_CONTENT_FEATURES_FILE = "DLNA.ORG_OP=01;DLNA.ORG_FLAGS=01700000000000000000000000000000"
# Realtime streams (radio, plugin sources): server controls data rate,
# player should not try to buffer ahead faster than the server delivers.
# Flags: 0x81700000 = Sender Paced + Streaming + Background + Connection Stalling + V1.5
DLNA_CONTENT_FEATURES_REALTIME = "DLNA.ORG_OP=00;DLNA.ORG_FLAGS=81700000000000000000000000000000"
ICY_HEADERS = {
    "icy-name": APPLICATION_NAME,
    "icy-description": f"{APPLICATION_NAME} - Your personal music assistant",
    "icy-version": "1",
    "icy-logo": MASS_LOGO_ONLINE,
}

INTERNAL_PCM_FORMAT = AudioFormat(
    # always prefer float32 as internal pcm format to create headroom
    # for filters such as dsp and volume normalization
    content_type=ContentType.PCM_F32LE,
    bit_depth=32,  # related to float32
    sample_rate=48000,  # static for flow stream, dynamic for anything else
    channels=2,  # static for flow stream, dynamic for anything else
)

# Seconds without a new chunk before the source is treated as stalled (above ffmpeg's ~15s reconnect window).
# Sources we read ourselves need a shorter socket timeout, see RADIO_STREAM_READ_TIMEOUT.
STREAM_STALL_TIMEOUT: Final[int] = 20
# Seconds a radio stream socket may stay silent before we reconnect.
# Must stay well below STREAM_STALL_TIMEOUT so the reconnect can deliver audio in time.
RADIO_STREAM_READ_TIMEOUT: Final[int] = 10
# Longer budget for the first chunk to allow for connect + probe.
STREAM_START_TIMEOUT: Final[int] = 30

# extra data / extra attributes keys
ATTR_FAKE_POWER: Final[str] = "fake_power"
ATTR_FAKE_VOLUME: Final[str] = "fake_volume_level"
ATTR_FAKE_MUTE: Final[str] = "fake_volume_muted"
ATTR_ANNOUNCEMENT_IN_PROGRESS: Final[str] = "announcement_in_progress"
ATTR_ANNOUNCEMENT_HELD_QUEUE: Final[str] = "announcement_held_queue"
ATTR_PREVIOUS_VOLUME: Final[str] = "previous_volume"
ATTR_GROUP_MEMBERS: Final[str] = "group_members"
ATTR_GROUP_VOLUME_SNAPSHOT: Final[str] = "group_volume_snapshot"
ATTR_VOLUME_TARGET: Final[str] = "volume_target"
ATTR_VOLUME_GLIDE: Final[str] = "volume_glide"
ATTR_ENABLED: Final[str] = "enabled"
ATTR_AVAILABLE: Final[str] = "available"
ATTR_REACHABLE: Final[str] = "reachable"
ATTR_DEVICE_PLAYBACK_STATE: Final[str] = "device_playback_state"
ATTR_POWERED: Final[str] = "powered"
ATTR_MUTE_LOCK: Final[str] = "mute_lock"
ATTR_ACTIVE_SOURCE: Final[str] = "active_source"
ATTR_SUPPORTED_FEATURES: Final[str] = "supported_features"
ATTR_MUTE_CONTROL: Final[str] = "mute_control"
ATTR_VOLUME_CONTROL: Final[str] = "volume_control"
ATTR_POWER_CONTROL: Final[str] = "power_control"
ATTR_PLAY_ACTION_IN_PROGRESS: Final[str] = "play_action_in_progress"
ATTR_IDLE_SINCE: Final[str] = "idle_since"
# a queue item the managed pool mixed into a dynamic queue
ATTR_MIXED_IN: Final[str] = "mixed_in"
# a queue item whose play request asked for the copy its origin pins it to
ATTR_SOURCE_PINNED: Final[str] = "source_pinned"
# the title a queue item shows on displays instead of its own details
ATTR_SHOWN_AS: Final[str] = "shown_as"

# Album type detection patterns
LIVE_INDICATORS = [
    r"\bunplugged\b",
    r"\bin concert\b",
    r"\bon stage\b",
    r"\blive\b",
]

SOUNDTRACK_INDICATORS = [
    r"\bsoundtrack\b",  # Catches all soundtrack variations
    r"\bmusic from the .* motion picture\b",
    r"\boriginal score\b",
    r"\bthe score\b",
    r"\bfilm score\b",
    r"(^|\b)score:\s*",  # e.g., "Score: The Two Towers"
    r"\bfrom the film\b",
    r"\boriginal.*cast.*recording\b",
]

# how often we report the playback progress in the player_queues controller
PLAYBACK_REPORT_INTERVAL_SECONDS = 30

# id of the output that plays on the player's own protocol, as against the id of an
# attached audio protocol
OUTPUT_PROTOCOL_NATIVE: Final[str] = "native"

# How a provider whose native protocol stands for a device of another make ranks below the
# vendor's own native protocol of that device (0, any domain not listed): of two native
# protocols of one device, the better ranked one is its native protocol, the other one its
# control protocol.
NATIVE_PRIORITY: Final[dict[str, int]] = {
    "hass_players": 1,
}

PROTOCOL_FEATURES: Final[set[PlayerFeature]] = {
    # Player features that may be copied from (inactive) protocol implementations
    PlayerFeature.PLAY_ANNOUNCEMENT,
    PlayerFeature.SET_MEMBERS,
}

ACTIVE_PROTOCOL_FEATURES: Final[set[PlayerFeature]] = {
    # Player features that may be copied from the active output protocol
    *PROTOCOL_FEATURES,
    PlayerFeature.ACCURATE_TIME,
    PlayerFeature.ENQUEUE,
    PlayerFeature.GAPLESS_PLAYBACK,
    PlayerFeature.MULTI_DEVICE_DSP,
    PlayerFeature.PAUSE,
}

FOREIGN_PROTOCOL_FEATURES: Final[set[PlayerFeature]] = {
    # Player features that may be copied from the audio protocol that plays an app
    # Music Assistant did not start
    PlayerFeature.NEXT_PREVIOUS,
    PlayerFeature.PAUSE,
    PlayerFeature.SEEK,
}

PLAYER_CONTROL_PROTOCOL: Final[str] = "follow_protocol"

# setup reason of a player without any protocol whose provider is not installed
SETUP_REASON_PROVIDER_NOT_INSTALLED: Final[str] = "provider_not_installed"

DEFAULT_PROVIDERS: Final[set[tuple[str, bool]]] = {
    # list of providers that are setup by default once
    # (and they can be removed/disabled by the user if they want to)
    # the boolean value indicates whether it needs to be discovered on mdns
    ("airplay", False),
    ("chromecast", False),
    ("dlna", False),
    ("sonos", True),
    ("bluesound", True),
    ("heos", True),
    ("wiim", True),
    ("party", False),
    # smart_fades refuses an automatic setup below its recommended hardware (see its
    # setup()); the auto-created config is then removed again at load time.
    ("smart_fades", False),
    ("lastfm_recommendations", False),
    ("playlist_metadata", False),
    # ambient_sounds provides out-of-the-box sound effects (e.g. for the queue
    # audio overlay feature) at zero resource cost until actually used
    ("ambient_sounds", False),
}

# The editorial part of the Marketplace, which the team edits per release.
CATALOG_POPULAR: Final[tuple[str, ...]] = (
    "spotify",
    "tidal",
    "qobuz",
    "filesystem_local",
    "sonos",
    "chromecast",
    "airplay",
    "spotify_connect",
    "airplay_receiver",
)
# what to suggest next to a provider that is set up
CATALOG_PAIRINGS: Final[dict[str, tuple[str, ...]]] = {
    "spotify": ("spotify_connect", "lastfm_scrobble"),
    "tidal": ("lastfm_scrobble",),
    "qobuz": ("lastfm_scrobble",),
    "airplay": ("airplay_receiver",),
}

# Seconds an external source may sit paused before we consider its session ended.
# Devices keep a source like Spotify Connect loaded and paused indefinitely, also once
# the app released the speaker, and offer nothing that tells an abandoned session apart
# from a real pause - so time is the only signal left. Kept generous because this is
# what a real pause is given before we stop presenting the source as resumable.
EXTERNAL_PAUSE_IDLE_TIMEOUT: Final[int] = 60

EXTERNAL_SOURCES: Final[set[str]] = {
    # list of sources that are definitely considered "external"
    # values are matched case-insensitive against the player's active_source
    # streaming services / connect sources
    "spotify",
    "spotify_connect",
    "spotify connect",
    "apple_music",
    "apple music",
    "tidal",
    "tidal_connect",
    "tidal connect",
    "qobuz",
    "deezer",
    "amazon_music",
    "amazon music",
    "pandora",
    "iheartradio",
    "napster",
    "rhapsody",
    "siriusxm",
    "soundcloud",
    "tunein",
    "tune in",
    "radioparadise",
    "radio paradise",
    "radiko",
    "juke",
    "alexa",
    "radio",
    "airplay",
    "chromecast",
    # bluetooth, used by bluesound and musiccast
    "bluetooth",
    "bluetooth audio",
    "bluetooth_audio",
    # physical/analog inputs (sonos, heos, musiccast, demo)
    "line-in",
    "linein",
    "line in",
    "line_in",
    "aux",
    "tuner",
    # tv / hdmi, used by sonos and bluesound
    "tv",
    "tv input",
    "hdmi arc",
    # local/usb playback on device (musiccast)
    "usb",
    "cd",
    # external, used by hass_players
    "external",
}

# object_id of the PROVIDER_EVENT that sends the blind block of a room correction session
ROOM_CORRECTION_BLIND_EVENT_ID: Final[str] = "room_correction/blind"

COLLECTION_ITEM_ID_SEPARATOR = "___"
