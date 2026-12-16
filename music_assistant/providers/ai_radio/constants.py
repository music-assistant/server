"""Constants for the AI Radio plugin."""

from __future__ import annotations

from typing import Any

from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

CONF_AI_ENGINE = "ai_engine"
CONF_TTS_ENGINE = "tts_engine"
CONF_TTS_LOUDNESS_BOOST = "tts_loudness_boost"
CONF_TIMEZONE = "timezone"
CONF_WEATHER_CITY = "weather_city"
CONF_WEATHER_COUNTRY = "weather_country"
CONF_WEATHER_PROVIDER = "weather_provider"
CONF_WEATHER_TIMEOUT = "weather_timeout_seconds"
CONF_SEARCH_PROVIDER = "search_provider"
CONF_SEARCH_URL = "search_url"
CONF_SEARCH_MAX_RESULTS = "search_max_results"
CONF_SEARCH_TIMEOUT = "search_timeout_seconds"

# providers load concurrently, so the plugin supplying the engines may still be
# loading when AI Radio initializes: wait this long for it before giving up
ENGINE_DISCOVERY_TIMEOUT = 30

# grace period for an engine that disappears while AI Radio is loaded. Generous enough
# to sit out a Home Assistant restart, so a running show is not torn down for it
ENGINE_RECHECK_GRACE = 300

# how long to wait before reloading after an engine stayed missing, matching the
# cadence the load path uses for its own retries
ENGINE_RETRY_DELAY = 120

TRANSLATION_OWNER = "provider.ai_radio"

# rules every bundled host ends with, so a persona text only has to describe its own style
SHARED_HOST_RULES = (
    "Write for spoken delivery: short sentences, no lists, no headings, no emojis, no stage "
    "directions. Never invent facts, dates or quotes; when you lack a detail, say less. Never "
    "mention being an AI. Name artists, tracks and albums in their original language and never "
    "translate them; when unsure of a name's original form, use its English form. Respelling a "
    "name for pronunciation is fine."
)
DEFAULT_LLM_INSTRUCTIONS = (
    "You are a warm, sharp, music-literate radio host, slightly premium without "
    "sounding formal. Keep segments concise, skip cliches and filler, use concrete "
    "details when you have them, and keep a believable flow from one segment into "
    f"the next. {SHARED_HOST_RULES}"
)
# segment prompts shared by the default host template and the bundled presets
SONG_TRANSITION_PROMPT = (
    "The previous track was <prev_songinfo> and the next track is <next_songinfo>. Bridge the two "
    "with one natural link, such as a shared era, scene, mood or a surprising contrast, then hand "
    "off by naming the next artist and title once. No filler, and mention the previous track at "
    "most in passing."
)
WEATHER_UPDATE_PROMPT = (
    "Using <weather_hourly> and <timestamp>, give a short spoken weather update: how it feels "
    "right now, what changes over the next few hours, and one practical tip if the forecast calls "
    "for it. Pick the two or three numbers that matter instead of reading the whole table."
)
NEWS_BULLETIN_PROMPT = (
    "Give a short global news bulletin anchored to <timestamp>. Search the web for today's "
    "headlines and pick two or three current, broadly relevant items, each in one or two spoken "
    "sentences, fact-focused and clearly separated. Lead with the item most listeners care about "
    "and skip speculation."
)
# appended to every AI query on top of the station's own instructions: how a name has to be
# spelled to survive the TTS engine is a pipeline concern, not a per-station style choice
TTS_PRONUNCIATION_INSTRUCTIONS = (
    "The output is sent directly to a text-to-speech engine. "
    "Always write names exactly as they should be spoken aloud. Replace stylized spellings, "
    "acronyms, abbreviations, and unusual artist or band names with their natural spoken "
    "equivalents. Never include the original spelling, pronunciation explanation, phonetic "
    "notation, or both versions. Output only the spoken version. Examples: INXS → In Excess; "
    "Mi-Sex → My Sex; P!nk → Pink; blink-182 → Blink One Eighty-Two. If a name could be "
    "mispronounced by the TTS engine, rewrite it into the clearest natural spoken form "
    "without explaining the change. "
    "Names and titles often stay in their original language while the voice reads everything "
    "with the pronunciation rules of the script's language. When a name would be mangled that "
    "way, respell it phonetically for the script's language so it still sounds like the "
    "original; leave names that already read correctly untouched."
)
MERGE_SECTION_PROMPT = (
    "Merge the drafts below into one coherent radio break. "
    "Preserve factual content, remove duplication, and make the "
    "final segment sound like one host speaking naturally.\n"
    "<section_drafts>"
)
DEFAULT_WEATHER_PROVIDER = "open_meteo"
DEFAULT_WEATHER_TIMEOUT_SECONDS = 20

# web search stays off until an operator points it at their own SearXNG instance;
# these defaults mirror websearch.DEFAULT_MAX_RESULTS / DEFAULT_TIMEOUT_SECONDS
DEFAULT_SEARCH_PROVIDER = "disabled"
DEFAULT_SEARCH_MAX_RESULTS = 5
DEFAULT_SEARCH_TIMEOUT_SECONDS = 6

# countries and US territories that use Fahrenheit for everyday temperatures
FAHRENHEIT_COUNTRY_CODES = frozenset(
    {"US", "PR", "GU", "VI", "AS", "MP", "LR", "MM", "BS", "BZ", "KY", "PW"}
)
# last-resort guard so a wedged engine fails the clip instead of hanging the session.
# Kept above the deadlines the engines apply themselves (120s in the OpenAI-compatible
# providers), so their own, more specific error is the one that surfaces.
AI_QUERY_TIMEOUT_SECONDS = 180

# ffprobe reports no status code, so its message is all we have to spot a failed render
TTS_SERVER_ERROR_MARKERS = ("Server returned 5XX", "HTTP error 5")

# a session whose renders (an AI query or a TTS call) fail this many times in a row stops
# asking the engines for RENDER_COOLDOWN_SECONDS: an engine that is out of quota or down
# fails every clip, and each attempt costs a request against that same quota
RENDER_FAILURES_BEFORE_COOLDOWN = 3
RENDER_COOLDOWN_SECONDS = 15 * 60

DEFAULT_TTS_LOUDNESS_BOOST = 3

# speech carries ~16 dB between its average level and its peaks, so a plain gain that
# reaches the target clips instead. speechnorm evens the clip out so the level is carried
# by the whole clip, the trim then places it, and the limiter backstops the peaks
TTS_SPEECHNORM_FILTER = "speechnorm=e=12.5:r=0.0005:l=1"
TTS_PEAK_CEILING_DB = -1.5

# one measurement stands in for every clip an engine voices, but a fragment of a few
# words is not representative enough of its level to become that reference
MIN_LOUDNESS_REFERENCE_SECONDS = 2

# a clip is seconds of audio, so a measurement that takes this long is a wedged fetch
LOUDNESS_MEASURE_TIMEOUT = 60

# ebur128 reports its absolute gate as the loudness when no audio rises above it
LOUDNESS_GATE_LUFS = -70.0

# a track without a known duration still has to count for something in the minute
# bookkeeping, so it is billed as an average length song
FALLBACK_TRACK_SECONDS = 210

# the queue only preloads the item after the current one, so a clip behind a song that fails
# or is skipped would be due before a slow engine finished it: clips this close are rendered
# ahead instead
RENDER_AHEAD_ITEMS = 2
# upcoming tracks one queue DJ pass plans breaks for, which bounds how long a pass holds the
# event loop on a very long queue
DJ_PLAN_AHEAD_TRACKS = 500

# spoken clips are handed to MA already decoded, so the filter chain runs once here
# instead of once per output
TTS_CLIP_PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE,
    sample_rate=48000,
    bit_depth=16,
    channels=2,
)

SUPPORTED_FEATURES: set[Any] = set()
EMPTY_SECTION_ID = "EMPTY_SECTION"
VALID_WEB_SEARCH_MODES = {"disabled", "allow", "force"}
WEB_SEARCH_MODE_RANK = {"disabled": 0, "allow": 1, "force": 2}

# QueueItem.extra_attributes keys carrying a clip's pending render state. Scalars only —
# extra_attributes is serialized to clients and persisted with the queue.
ATTR_SESSION_ID = "ai_radio_session_id"
ATTR_STATION_ID = "ai_radio_station_id"
ATTR_PROMPT = "ai_radio_prompt"
ATTR_MAX_CHARS = "ai_radio_max_chars"
ATTR_WEB_SEARCH_MODE = "ai_radio_web_search_mode"
ATTR_RENDERED_TEXT = "ai_radio_rendered_text"
ATTR_HOST_ID = "ai_radio_host_id"
ATTR_QUEUE_DJ = "ai_radio_queue_dj"
ATTR_GAP_NEXT_ID = "ai_radio_gap_next_id"
# queue attributes are scalar, so the section ids travel as a JSON array
ATTR_SECTION_IDS = "ai_radio_section_ids"
# the slot kind a clip was planned for: between_songs, start_of_playlist or end_of_playlist
ATTR_SLOT_WHEN = "ai_radio_slot_when"
# wall-clock time.time() of the moment a clip started playing
ATTR_AIRED_AT = "ai_radio_aired_at"
ATTR_WEATHER_REQUIRED = "ai_radio_weather_required"
# per-section opt-in: a break from a section that allows it may carry its tail over the
# next record's intro (a "post")
ATTR_ALLOW_POST = "ai_radio_allow_post"

# A post plays the last `overlap` seconds of a break over the next record's intro, with the
# record ducked under the voice. With a break of B seconds and W seconds of intro before the
# vocal:
#
#   overlap = min(W - VOICE_OVER_RAMP, B - POST_MIN_HEAD_SECONDS)  # noqa: ERA001
#
# so the music is back at full level (the stream controller's ramp) when the vocal enters.
POST_MIN_SECONDS = 1.5  # shortest overlap worth doing; below it the break plays whole
POST_MIN_HEAD_SECONDS = 1.0  # the break keeps at least this much before the record comes in
# MA's lyrics lookup walks every metadata provider; past this budget the break plays whole
POST_LYRICS_TIMEOUT = 8.0
# the analysed vocal onset replaces the lyric one only when it is this much later. In blind
# listening on a real library, the analysis was early far more often than the lyrics were
# late, and posts timed from the analysis this much later were preferred 9 times out of 10.
POST_ANALYSIS_ONSET_LEAD = 5.0
# loading the next record resolves its stream details with its provider; same budget
POST_LOAD_TIMEOUT = 8.0

# placeholders resolved at render time rather than at plan time, so the aired script
# reflects the moment it plays
DEFERRED_PLACEHOLDERS = frozenset({"<timestamp>", "<weather_hourly>", "<weather_daily>"})

# the deferred placeholders that need a successful weather fetch to say anything at all
WEATHER_PLACEHOLDER_TOKENS = ("<weather_hourly>", "<weather_daily>")

# substituted for an unresolved weather token in clips that still air
NO_WEATHER_DATA_INSTRUCTION = (
    "(no weather data available - leave out all weather talk, do not invent a forecast)"
)

# HA drops a tts_proxy token 60s after its last use at the lowest configurable time_memory
CLIP_STREAMDETAILS_EXPIRATION = 60

# a cached clip with less life than this left is not worth handing out, so it is re-minted
MIN_CLIP_MEDIA_LIFETIME = 5

# refetch hints broadcast as PROVIDER_EVENT payloads ({"event": <name>}); they carry no
# state, so the unfiltered broadcast cannot bypass the per-user filtering of the endpoints
EVENT_HOSTS_UPDATED = "hosts_updated"
EVENT_STATIONS_UPDATED = "stations_updated"
EVENT_SECTIONS_UPDATED = "sections_updated"
EVENT_QUEUE_DJ_UPDATED = "queue_dj_updated"
