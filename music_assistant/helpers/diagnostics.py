"""
Always-on diagnostics capture and sanitization helpers.

This module is intentionally stdlib-only and free of any Music Assistant imports so the
capture handler can be installed at the earliest possible moment (before the server core
is even constructed) and adopted later by the diagnostics controller. The always-on cost
is limited to one logging handler doing bounded, in-memory ring buffer appends;
sanitization and report building only happen when a report is explicitly requested.
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
import secrets
import time
import traceback
from collections import OrderedDict, deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from typing import NamedTuple

# bounds for the captured data (everything in memory, so keep it small)
LOG_RING_MAXLEN = 300
MAX_EXCEPTION_FINGERPRINTS = 100
MAX_TRACEBACK_CHARS = 6000
MAX_MESSAGE_CHARS = 500
TRACEBACK_FRAME_LIMIT = 50

# how long to work on a whole log before a pause: without one, the event loop can not keep up
# with streaming audio
LOG_WORK_SECONDS = 0.005
LOG_PAUSE_SECONDS = 0.005

REDACTION_NOTICE = (
    "This report is automatically redacted: passwords, tokens, cookies, account names, "
    "e-mail addresses, IP and MAC addresses, the names of players, users and private "
    "servers, home directories and the folders and names of media files are replaced by "
    "placeholders. Most placeholders hold a random code, so identical values can still be "
    "correlated within the report. Names of songs, artists, playlists and stations can "
    "appear in a logged error."
)

# mixed into every placeholder: without it a MAC address or a common name could be
# recovered from its hash by trying them all
_PLACEHOLDER_SALT = secrets.token_bytes(16)

# file extensions that reveal (music) library content when they appear in a path
_MEDIA_FILE_EXTENSIONS = (
    "aac|ac3|aif|aiff|alac|ape|asx|avi|cue|dff|dsf|dts|eac3|flac|gif|jpeg|jpg|lrc|m3u|"
    "m3u8|m4a|m4b|m4p|m4v|mka|mkv|mov|mp3|mp4|mpc|nfo|oga|ogg|opus|pls|png|tta|wav|webm|"
    "webp|wma|wv|xspf"
)

# absolute code paths -> relative to site-packages / music_assistant root
_RE_SITE_PACKAGES_PATH = re.compile(r"(?:[A-Za-z]:)?[^\s\"']*[/\\]site-packages[/\\]")
_RE_MASS_ROOT_PATH = re.compile(r"(?:[A-Za-z]:)?[^\s\"']*[/\\]music_assistant[/\\]")
# URL userinfo (user:pass@host) and query strings (tokens/signatures live there)
_RE_URL_USERINFO = re.compile(r"(\w+://)[^/\s@\"']+@")
# the exact values are replaced before, so a query can hold placeholders
_QUERY = r"\?(?:[^\s\"'<>]|<redacted-[^\s<>]+>)*"
_RE_URL_QUERY = re.compile(rf"(\w+://(?:[^\s\"'<>]|<redacted-[^\s<>]+>)*?){_QUERY}")
# query strings on path-style (relative) request URLs, e.g. OAuth callbacks
_RE_PATH_QUERY = re.compile(rf"(?<!\w)(/[^\s\"'<>?]*)(?=\?[^\s\"'>]){_QUERY}")
# secrets: JWT's, Authorization header schemes, key=value assignments, long token blobs
_RE_JWT = re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*")
_RE_AUTH_SCHEME = re.compile(r"(?i)\b(bearer|basic|digest)\s+[A-Za-z0-9\-._~+/=]{16,}")
_RE_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b([\w-]*(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|auth|"
    r"authorization|credentials?|access[_-]?key|private[_-]?key|passphrase|session[_-]?id|"
    r"cookie|csrf))\b"
    # a captured message can be cut off before its closing quote
    r"(\"?'?\s*[=:]\s*)(\"[^\"\r\n]*(?:\"|\Z)|'[^'\r\n]*(?:'|\Z)|[^\s\"',;&]+)"
)
# the content of a cookie header: three or more name=value pairs in a row, except for the
# weights (q=0.8) in an accept header
_RE_COOKIES = re.compile(r"(?:\b(?!q=)[\w-]+=[^;\s\"']*;\s*){2,}[\w-]+=[^;\s\"']*")
# a user name as a (failed) sign-in reports it, which can be one this server does not know
_RE_USERNAME = re.compile(r"(?i)\b(user(?:name)?\s)(\"[^\"\r\n]*\"|'[^'\r\n]*')")
# the name or id of the account that a provider signed in with
_RE_SIGNED_IN_ACCOUNT = re.compile(
    r"((?i:\b(?:logged|signed) in(?: to [^\r\n]+?)?|\bconnected to [^\r\n]+?) as (?:user )?|"
    r"\bauthenticated for ui[dn] )([^\r\n]+)"
)
# long token blobs: 32+ chars of token-ish alphabet containing at least one digit
# (the digit requirement spares long snake_case identifiers and module paths)
_RE_LONG_TOKEN = re.compile(
    r"(?<![A-Za-z0-9+_-])(?=[A-Za-z0-9+_-]*\d)[A-Za-z0-9+_-]{32,}(?![A-Za-z0-9+_-])"
)
# media library paths: full paths, which start with a separator, and relative paths and
# bare filenames; these may contain spaces, so prose directly in front of one is redacted
# along with it unless it is a known lead-in (privacy beats message fidelity here)
_MEDIA_EXTENSION = rf"\.(?:{_MEDIA_FILE_EXTENSIONS})\b(?![\w.-]*[/\\])"
_RE_MEDIA_EXTENSION = re.compile(_MEDIA_EXTENSION, re.IGNORECASE)
_RE_MEDIA_PATH = re.compile(
    # the quote in front of one is not the apostrophe at the end of a word
    rf"(?<![^\s\"'(\[=:,>])(?<!\w\w')(?:[A-Za-z]:)?(?:[/\\][^/\\\r\n]*?)+{_MEDIA_EXTENSION}",
    re.IGNORECASE,
)
_RE_RELATIVE_MEDIA_PATH = re.compile(
    r"(?<![\w/\\.])[^\s/\\:\"'<>|(](?:[^:\"'<>|\r\n]|(?<=[^\s:(\[=,])'|'(?=n' ))*?"
    rf"{_MEDIA_EXTENSION}",
    re.IGNORECASE,
)
_RE_MEDIA_PATH_LEAD_IN = re.compile(
    r"\W*(?:error|failed|failure|unable|could not|couldn't|can ?not|can't|skipping|ignoring|"
    r"invalid|image not found|no embedded image)\b[^/\\]*?"
    r"\b(?:processing|parsing|parse|reading|read|open|scanning|for|of|from|to|file|sheet|"
    r"track|image)\s+",
    re.IGNORECASE,
)
# folders below the places where media is usually stored or mounted
_MEDIA_ROOTS = (
    r"/(?:media|mnt|music|nas|share|shares|srv|storage|volume\d+|Volumes)|"
    r"/tmp/filesystem_[\w-]+"
)
# the quote that opens a folder, and what is in it up to the quote that closes it: the same one,
# in front of a space or a punctuation mark, unless another one behind it closes the folder, as
# in 'Guns N' Roses'
_OPENING_QUOTE = r"(?P<quote>['\"])"
_QUOTE_END = r"(?P=quote)(?:[\s,:;.)\]}]|\Z)"
_QUOTED_REST = (
    rf"[^\r\n]*?(?=(?<!\\){_QUOTE_END}"
    rf"(?!(?:(?!(?P=quote))[^\r\n]|(?<=\w)(?P=quote)(?=\w))*(?<![\s(\[{{=:,]){_QUOTE_END}))"
)
# what follows the root of a folder without quotes: up to the colon in front of an error or the
# folder it is mounted on, or else up to the first space that has no further path separator behind
# it and no word that is written like a title
_FOLDER_REST = (
    r"/(?:[^\r\n]*?(?=: | on /)|(?:[^\s:,\"']|(?<=\w)'(?=\w)| (?=[^:,\"'\r\n]*/|[&-] |[^\Wa-z_]))*)"
)
_RE_MEDIA_FOLDER = re.compile(
    rf"(?:(?<={_OPENING_QUOTE})({_MEDIA_ROOTS})(?=/){_QUOTED_REST}|"
    rf"(?<![^\s\"'(\[=:,])({_MEDIA_ROOTS}){_FOLDER_REST})"
)
# folders that are relative to the root of a library, which only the text in front of them tells
# apart; an absolute path, a placeholder and the template of a message are left alone
_RELATIVE_FOLDER = r"(?![/<{%])[^\r\n]+?"
_RE_LIBRARY_FOLDER = re.compile(
    rf"(\b[Ss]can(?:ning)? (?:folder|directory) |WebDAV error scanning |"
    rf"\b(?:filesystem_\w+|webdav)(?:--\w+)?://\w+/){_RELATIVE_FOLDER}(?=: |$)|"
    # an album is often in a folder with a dash in its name, so this one goes up to the last dash
    rf"(\bError refreshing (?:album|artist) )(?![<{{%])[^\r\n]+(?= - )|"
    rf"( could not be read \(e\.g\. |\bunavailable folder\(s\): |"
    rf"\b(?:folder|path) does not exist: )"
    rf"{_RELATIVE_FOLDER}(?=\)?$)|"
    rf"(\bArtist folder ){_RELATIVE_FOLDER}(?= can not be read)|"
    # what other sources can not find is a number or a URL
    rf"(\b(?:Album|Artist|Podcast|Item|folder|Cloud path) not found: )"
    rf"(?!\w+://)(?=[^\r\n]*/){_RELATIVE_FOLDER}(?=$)",
    re.MULTILINE,
)
_RE_QUOTED_LIBRARY_FOLDER = re.compile(
    r"((?:\bDuplicate name|\bin folder|\bSkipping(?: directory)?|\bFolder|\bitem|"
    # the error itself has the bare name of the folder
    r"\b[Ss]can(?:ning)? directory [^\r\n]*\[Errno \d+\] [^\r\n:'\"]+:) "
    rf"{_OPENING_QUOTE})(?![/<{{%]){_QUOTED_REST}"
)
_RE_WEBDAV_URL = re.compile(r"(?<=WebDAV connection timeout: )\S+")
# network shares, as a URL or as //server/share
_RE_SHARE = re.compile(
    rf"\b((?i:smb|cifs|nfs|afp|s?ftp|webdavs?)://)[^\s\"',/]+(?:{_FOLDER_REST})?|"
    rf"(?<![\w:/])(//)(?:[^\s\"'/@]+@)?[\w.-]+{_FOLDER_REST}"
)
# the name of a network share and its server as a failed mount reports them, also of a share that
# is not saved because it did not mount
_RE_SHARE_NAME = re.compile(
    r"(\b(?:(?:Unable|Not allowed) to mount|Not mounting|Mounting|Mount|[Nn]etwork share) )"
    r"([a-z0-9_]+)(?=: | on | did not | is not | was | can not | with )|"
    r"(\bdenied by server while mounting )([^\r\n]+)"
)
_RE_SHARE_SERVER = re.compile(
    r"(?:(?<=\bUnable to resolve )|(?<=\bcould not resolve address for )|"
    r"(?<=\bFailed to resolve server ))[^\s:,]+(?=, make sure|:)"
)
_RE_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
# MAC addresses (also common as/inside player ids), colon, dash or underscore separated
_RE_MAC_ADDRESS = re.compile(
    r"(?<![0-9A-Fa-f:-])[0-9A-Fa-f]{2}(?:[:_-]|%3A)(?:[0-9A-Fa-f]{2}(?:[:_-]|%3A)){4}"
    r"[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])"
)
# MAC addresses without separators: behind the prefix of a player id, or a word of its own
# that holds both letters and digits (which spares timestamps) or is the id of a PTP clock
_RE_COMPACT_MAC_ADDRESS = re.compile(
    r"(?<![0-9A-Za-z])(?:(ap|up|RINCON_)([0-9A-Fa-f]{12})|"
    # the address of an object is no MAC address, also when its repr is shortened with dots
    r"(?<!\.\.)((?=\d*[A-Fa-f])(?=[A-Fa-f]*\d)[0-9A-Fa-f]{12}|"
    r"[0-9A-Fa-f]{6}(?i:fffe)[0-9A-Fa-f]{6})(?![0-9A-Za-z]))"
)
_RE_SONOS_HOUSEHOLD = re.compile(r"\bSonos_\w{20,}(?:\.\w+)?")
# the name a device announces itself with over mDNS, as in "name._googlecast._tcp.local"
_RE_MDNS_NAME = re.compile(
    r"(?:(?<=[\"'])[^\"'\r\n]+?|[^\s\"'(\[=]+?)(?=\._[\w-]+\._(?:tcp|udp)\b)"
)
# the name of a device that the library talking to it logs, as in "[name(host):8009]" for a
# Cast device and "non-compliant client name (make model, software" for a Sendspin client,
# where an ESPHome device or another server has its host name for a model
_RE_LOGGED_DEVICE = re.compile(
    r"(?:(?<=\A\[)|(?<=\s\[))[^\r\n]+?(?=\([^()\s]*\):\d+\])|"
    r"(?<=non-compliant client )[^\r\n]+?(?= \()|"
    r"(?:(?<=\(ESPHome )|(?<=\(Music Assistant ))(?!home-assistant-voice)"
    r"[^,\r\n]+?(?=, software)"
)
# host names of a home network, and any host that serves Home Assistant on its own port
_RE_LOCAL_HOST = re.compile(
    r"(?i)(?:(?<=://)|(?<![\w./<-]))"
    r"(?!(?:homeassistant|musicassistant|music-assistant)\.local\b)"
    r"([a-z0-9](?:[\w-]|\.(?=\w))*?)"
    r"(\.(?:local|lan|home|internal|localdomain|home\.arpa|fritz\.box))(?![\w(\[=-]|\.\w)"
)
_RE_HOME_ASSISTANT_HOST = re.compile(
    r"(?i)(?<![\w.<-])(?!homeassistant\.local)[a-z][\w-]*(?:\.[\w-]+)+(?=:8123\b)"
)
# Home Assistant entities, whose id is made of the name of a device or a person
_RE_ENTITY_ID = re.compile(
    # behind a slash it can be the name of a source file
    r"(?<![\w.])(media_player|person|device_tracker)\.(?!py[ci]?\b)(\w+)(?![\w(])"
)
# IPv6 first (so IPv4-mapped addresses are redacted as a whole), candidates are
# verified with the ipaddress module to avoid eating timestamps and MAC addresses
_RE_IPV6_CANDIDATE = re.compile(
    r"(?<![\w.:])(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}(?![\w:])"
    r"|(?<![\w.:])[0-9A-Fa-f:]*::[0-9A-Fa-f:.]*(?![\w:.])"
)
_RE_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_RE_HOME_DIR = re.compile(r"(?:/(?:Users|home)/|[A-Za-z]:\\Users\\)[^/\\\s:;,'\"]+")
# the start of a record in the log file: the time, and the level, thread and logger
_RE_LOG_RECORD = re.compile(
    r"((?:\A|\n)\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} )(\w+ \([^\r\n]*?\) \[[^\]\r\n]*\] )"
)


class PersonalData:
    """The names, folders and secrets of an install that its diagnostics may not hold."""

    def __init__(
        self,
        names: Mapping[str, str] | None = None,
        folders: Collection[str] = (),
        secret_values: Mapping[str, str] | None = None,
    ) -> None:
        """
        Initialize the personal data.

        :param names: The names of players, users and servers, each with what replaces it. They
            are replaced in whatever case a text has them.
        :param folders: The folders, as a path or a URL, to replace together with everything
            below them. One right below the root, as "/audiobooks", stays readable itself.
        :param secret_values: The passwords and other values a user entered, each with what
            replaces it.
        """
        self._names = {name.casefold(): value for name, value in (names or {}).items()}
        self._secret_values = dict(secret_values or {})
        self._names_pattern = _compile_any(names or {}, r"(?i)(?<!\w)(?:{})(?!\w)")
        self._secrets_pattern = _compile_any(self._secret_values, r"(?<!\w)(?:{})(?!\w)")
        self._folders_pattern = _compile_any(
            folders,
            rf"(?:(?<={_OPENING_QUOTE})({{}})(?=/){_QUOTED_REST}|"
            rf"(?<![\w/])({{}})(?:{_FOLDER_REST}|(?![\w/])))"
            # the query of a URL
            rf"(?:{_QUERY})?",
        )

    def redact_secrets(self, text: str) -> str:
        """
        Return a text without the secret values and the folders.

        :param text: The raw text to redact.
        """
        if self._secrets_pattern:
            text = self._secrets_pattern.sub(lambda m: self._secret_values[m.group(0)], text)
        if self._folders_pattern:
            text = self._folders_pattern.sub(_redact_known_folder, text)
        return text

    def redact_names(self, text: str) -> str:
        """
        Return a text without the names.

        :param text: The text to redact.
        """
        if self._names_pattern:
            text = self._names_pattern.sub(
                # a few letters have another case that casefold() does not know
                lambda m: self._names.get(m.group(0).casefold(), "<redacted-name>"),
                text,
            )
        return text


def get_placeholder(kind: str, value: str) -> str:
    """
    Return the placeholder for a private value, the same one every time while the server runs.

    :param kind: What the value is, such as "player".
    :param value: The value to replace.
    """
    digest = hashlib.blake2b(value.encode(), digest_size=4, key=_PLACEHOLDER_SALT)
    return f"<{kind}-{digest.hexdigest()}>"


def sanitize_text(text: str, personal_data: PersonalData | None = None) -> str:
    """
    Redact privacy-sensitive data from a text snippet.

    Applied to every string that ends up in a diagnostics report (log messages,
    tracebacks, error strings): redacts home directories, media files and folders, URL
    credentials/query strings, secrets/tokens, e-mail addresses, IP addresses, MAC
    addresses and the host names of a home network, and shortens absolute code paths to be
    relative to the application root.

    :param text: The raw text to sanitize.
    :param personal_data: The personal data of this install to redact as well.
    """
    # a pattern that is slow on a long log is skipped for a text that can not match it
    if "site-packages" in text:
        text = _RE_SITE_PACKAGES_PATH.sub("", text)
    if "music_assistant" in text:
        text = _RE_MASS_ROOT_PATH.sub("music_assistant/", text)
    # the exact values go first, as the patterns below can replace a part of one
    if personal_data:
        text = personal_data.redact_secrets(text)
    text = redact_url_credentials(text)
    text = _RE_PATH_QUERY.sub(r"\1?<redacted-query>", text)
    text = _RE_COOKIES.sub("<redacted-cookies>", text)
    text = _RE_JWT.sub("<redacted-token>", text)
    text = _RE_AUTH_SCHEME.sub(r"\1 <redacted>", text)
    text = _RE_SECRET_ASSIGNMENT.sub(r"\1\2<redacted>", text)
    text = _RE_USERNAME.sub(r"\1<redacted-username>", text)
    if " as " in text or " for ui" in text:
        text = _RE_SIGNED_IN_ACCOUNT.sub(_redact_account, text)
    text = _RE_SONOS_HOUSEHOLD.sub("<redacted-token>", text)
    if "._tcp" in text or "._udp" in text:
        text = _RE_MDNS_NAME.sub(_redact_device, text)
    if "(" in text:
        text = _RE_LOGGED_DEVICE.sub(_redact_logged_device, text)
    text = _RE_LONG_TOKEN.sub("<redacted-token>", text)
    if "//" in text:
        text = _RE_SHARE.sub(_redact_share, text)
    text = _RE_SHARE_NAME.sub(_redact_share_name, text)
    if "resolve" in text:
        text = _RE_SHARE_SERVER.sub(_redact_host, text)
    if _RE_MEDIA_EXTENSION.search(text):
        text = _RE_MEDIA_PATH.sub(_redact_media_path, text)
        text = _RE_RELATIVE_MEDIA_PATH.sub(_redact_media_path, text)
    text = _RE_MEDIA_FOLDER.sub(_redact_media_folder, text)
    text = _RE_WEBDAV_URL.sub(_redact_webdav_url, text)
    text = _RE_LIBRARY_FOLDER.sub(_redact_library_folder, text)
    text = _RE_QUOTED_LIBRARY_FOLDER.sub(_redact_library_folder, text)
    text = _RE_EMAIL.sub("<redacted-email>", text)
    text = _RE_MAC_ADDRESS.sub(_redact_mac, text)
    text = _RE_COMPACT_MAC_ADDRESS.sub(_redact_compact_mac, text)
    text = _RE_IPV6_CANDIDATE.sub(_redact_ip, text)
    text = _RE_IPV4.sub(_redact_ip, text)
    text = _RE_HOME_DIR.sub("~", text)
    text = _RE_ENTITY_ID.sub(_redact_entity, text)
    if personal_data:
        text = personal_data.redact_names(text)
    text = _RE_LOCAL_HOST.sub(_redact_local_host, text)
    if ":8123" in text:
        text = _RE_HOME_ASSISTANT_HOST.sub(_redact_host, text)
    return text


def sanitize_log(log: str, personal_data: PersonalData | None = None) -> str:
    """
    Redact privacy-sensitive data from a whole log file, as sanitize_text() does for one text.

    This can take many seconds, so run it in a thread. It pauses often to leave a server that
    is streaming audio the time for that.

    :param log: The content of the log file.
    :param personal_data: The personal data of this install to redact as well.
    """
    # a log that grew large mostly repeats itself
    sanitized: dict[str, str] = {}
    pause_at = time.monotonic() + LOG_WORK_SECONDS

    def sanitize_once(text: str) -> str:
        nonlocal pause_at
        if (result := sanitized.get(text)) is None:
            result = sanitized[text] = sanitize_text(text, personal_data)
            if time.monotonic() >= pause_at:
                time.sleep(LOG_PAUSE_SECONDS)
                pause_at = time.monotonic() + LOG_WORK_SECONDS
        return result

    parts: list[str] = []
    position = 0
    for record in _RE_LOG_RECORD.finditer(log):
        logged_at, origin = record.groups()
        parts += (sanitize_once(log[position : record.start()]), logged_at, sanitize_once(origin))
        position = record.end()
    parts.append(sanitize_once(log[position:]))
    return "".join(parts)


def redact_url_credentials(text: str) -> str:
    """
    Redact the query string and userinfo (where tokens and passwords live) of every URL in a text.

    :param text: The raw text to redact.
    """
    text = _RE_URL_QUERY.sub(r"\1?<redacted-query>", text)
    return _RE_URL_USERINFO.sub(r"\1<redacted>@", text)


def sanitize_data[DataT](data: DataT, personal_data: PersonalData | None = None) -> DataT:
    """
    Recursively sanitize all strings (including dict keys) inside a data structure.

    :param data: Plain data (dicts/lists/tuples/scalars) to sanitize in depth.
    :param personal_data: The personal data of this install to redact as well.
    """
    if isinstance(data, str):
        return sanitize_text(data, personal_data)  # type: ignore[return-value]
    if isinstance(data, dict):
        return {  # type: ignore[return-value]
            sanitize_data(key, personal_data): sanitize_data(value, personal_data)
            for key, value in data.items()
        }
    if isinstance(data, tuple):
        return tuple(sanitize_data(value, personal_data) for value in data)  # type: ignore[return-value]
    if isinstance(data, list):
        return [sanitize_data(value, personal_data) for value in data]  # type: ignore[return-value]
    return data


class CapturedLogRecord(NamedTuple):
    """A single captured (WARNING or higher) log record."""

    created: float
    level: str
    logger_name: str
    message: str


@dataclass
class CapturedException:
    """Aggregated info for one unique exception fingerprint."""

    fingerprint: str
    exc_type: str
    origin: str
    logger_name: str
    level: str
    message: str
    traceback_exc: traceback.TracebackException
    first_seen: float
    last_seen: float
    count: int = 1

    def render_traceback(self) -> str:
        """Render the representative traceback as text (may read source files)."""
        try:
            return "".join(self.traceback_exc.format())[-MAX_TRACEBACK_CHARS:]
        except Exception as err:  # noqa: BLE001 - rendering a traceback can fail in any way
            return f"<traceback rendering failed: {err!r}>"


class DiagnosticsLogHandler(logging.Handler):
    """
    Root-logger handler that captures warnings/errors for the diagnostics report.

    Keeps a bounded ring of recent WARNING+ records plus exception aggregates keyed by
    fingerprint (exception type + raise site + topmost music_assistant frame). All data
    stays in memory as-is; sanitization happens only when a report is built.
    """

    def __init__(self) -> None:
        """Initialize the capture handler."""
        super().__init__(level=logging.WARNING)
        self.installed_at = time.monotonic()
        self.log_ring: deque[CapturedLogRecord] = deque(maxlen=LOG_RING_MAXLEN)
        self.exceptions: OrderedDict[str, CapturedException] = OrderedDict()

    def emit(self, record: logging.LogRecord) -> None:
        """Capture a single log record (may never raise or block)."""
        try:
            message = record.getMessage()[:MAX_MESSAGE_CHARS]
            self.log_ring.append(
                CapturedLogRecord(record.created, record.levelname, record.name, message)
            )
            if record.exc_info and record.exc_info[0] is not None:
                self._capture_exception(record, message)
        except Exception:  # noqa: S110, BLE001 - capturing diagnostics may never break logging itself
            pass

    def snapshot(self) -> tuple[list[CapturedLogRecord], list[CapturedException]]:
        """Return a point-in-time copy of the captured log ring and exception aggregates."""
        self.acquire()
        try:
            return list(self.log_ring), [replace(entry) for entry in self.exceptions.values()]
        finally:
            self.release()

    def clear(self) -> None:
        """Clear all captured data (intended for tests)."""
        self.acquire()
        try:
            self.log_ring.clear()
            self.exceptions.clear()
        finally:
            self.release()

    def _capture_exception(self, record: logging.LogRecord, message: str) -> None:
        """Aggregate an exception attached to a log record by fingerprint."""
        assert record.exc_info is not None  # guarded by caller
        exc_type, exc_value, exc_tb = record.exc_info
        if exc_type is None or exc_value is None:
            return
        # walk the raw traceback frames without touching linecache/source files,
        # keeping this always-on path cheap
        raise_site = ""
        raise_site_key = ""
        origin = ""
        origin_key = ""
        frame_tb = exc_tb
        while frame_tb is not None:
            code = frame_tb.tb_frame.f_code
            raise_site = f"{code.co_filename}:{frame_tb.tb_lineno} in {code.co_name}"
            raise_site_key = f"{code.co_filename}:{code.co_name}"
            if "music_assistant" in code.co_filename:
                origin = raise_site
                origin_key = raise_site_key
            frame_tb = frame_tb.tb_next
        exc_type_name = exc_type.__qualname__ if exc_type else "UnknownError"
        # fingerprint on function granularity (not line numbers) so retries/loops aggregate
        fingerprint_source = f"{exc_type_name}|{raise_site_key}|{origin_key}"
        fingerprint = hashlib.sha256(fingerprint_source.encode()).hexdigest()[:12]
        if entry := self.exceptions.get(fingerprint):
            entry.count += 1
            entry.last_seen = record.created
            self.exceptions.move_to_end(fingerprint)
            return
        # capture structured traceback metadata once per unique fingerprint;
        # lookup_lines=False defers all source file (linecache) reads to report time
        traceback_exc = traceback.TracebackException(
            exc_type,
            exc_value,
            exc_tb,
            limit=TRACEBACK_FRAME_LIMIT,
            lookup_lines=False,
            compact=True,
        )
        self.exceptions[fingerprint] = CapturedException(
            fingerprint=fingerprint,
            exc_type=exc_type_name,
            origin=origin or raise_site,
            logger_name=record.name,
            level=record.levelname,
            message=message,
            traceback_exc=traceback_exc,
            first_seen=record.created,
            last_seen=record.created,
        )
        while len(self.exceptions) > MAX_EXCEPTION_FINGERPRINTS:
            self.exceptions.popitem(last=False)


def install_diagnostics_log_handler() -> DiagnosticsLogHandler:
    """
    Install (or return the already installed) diagnostics capture handler.

    Idempotent: attaches a single handler instance to the root logger so warnings,
    errors and exceptions are captured from the earliest moment possible, independent
    of controller setup order (also covers embedded usage where __main__ is not used).
    """
    root_logger = logging.getLogger()
    for handler in root_logger.handlers:
        if isinstance(handler, DiagnosticsLogHandler):
            return handler
    handler = DiagnosticsLogHandler()
    root_logger.addHandler(handler)
    return handler


def _compile_any(values: Collection[str], template: str) -> re.Pattern[str] | None:
    """Compile a template around an alternation of literal values, None without any."""
    if not values:
        return None
    # the longest first, so a value that holds another one is replaced as a whole
    alternatives = "|".join(re.escape(value) for value in sorted(values, key=len, reverse=True))
    return re.compile(template.replace("{}", alternatives))


def _redact_account(match: re.Match[str]) -> str:
    """Replace the matched account with a stable placeholder behind its lead-in."""
    return match.group(1) + get_placeholder("account", match.group(2))


def _redact_media_path(match: re.Match[str]) -> str:
    """Replace a matched media file path with a stable placeholder plus extension."""
    path = match.group(0)
    lead_in = lead.group(0) if (lead := _RE_MEDIA_PATH_LEAD_IN.match(path)) else ""
    path = path[len(lead_in) :]
    extension = path.rsplit(".", 1)[-1].lower()
    return f"{lead_in}{get_placeholder('path', path)}.{extension}"


def _redact_media_folder(match: re.Match[str]) -> str:
    """Replace a matched folder with a stable placeholder below its (common) root."""
    return f"{match.group(2) or match.group(3)}/{get_placeholder('path', match.group(0))}"


def _redact_known_folder(match: re.Match[str]) -> str:
    """Replace what is in a folder of the user, and the folder unless it is below the root."""
    folder = match.group(2) or match.group(3)
    placeholder = get_placeholder("path", match.group(0))
    if folder.rfind("/") > 0:
        return placeholder
    return folder if match.group(0).rstrip("/") == folder else f"{folder}/{placeholder}"


def _redact_webdav_url(match: re.Match[str]) -> str:
    """Replace a matched URL of a WebDAV folder with a stable placeholder."""
    return get_placeholder("path", match.group(0))


def _redact_library_folder(match: re.Match[str]) -> str:
    """Replace a matched folder of a library with a stable placeholder behind its lead-in."""
    lead_in = match.group(match.lastindex or 0)
    return lead_in + get_placeholder("path", match.group(0)[len(lead_in) :])


def _redact_share(match: re.Match[str]) -> str:
    """Replace a matched network share with a stable placeholder behind its scheme."""
    return f"{match.group(1) or match.group(2)}{get_placeholder('share', match.group(0))}"


def _redact_share_name(match: re.Match[str]) -> str:
    """Replace the matched name of a network share with a stable placeholder."""
    lead_in, name = match.group(1) or match.group(3), match.group(2) or match.group(4)
    return lead_in + get_placeholder("share", name)


def _redact_mac(match: re.Match[str]) -> str:
    """Replace a matched MAC address with a stable placeholder."""
    return _get_mac_placeholder(match.group(0))


def _redact_compact_mac(match: re.Match[str]) -> str:
    """Replace a matched MAC address without separators, keeping the prefix of a player id."""
    prefix = match.group(1) or ""
    return prefix + _get_mac_placeholder(match.group(2) or match.group(3))


def _get_mac_placeholder(mac_address: str) -> str:
    """Return the placeholder of a MAC address, the same one in whatever way it is written."""
    return get_placeholder("mac", re.sub(r"%3a|[^0-9a-f]", "", mac_address.lower()))


def _redact_device(match: re.Match[str]) -> str:
    """Replace a matched device name with a stable placeholder."""
    return get_placeholder("device", match.group(0))


def _redact_logged_device(match: re.Match[str]) -> str:
    """Replace the matched name of a device with the placeholder of the player of that name."""
    return get_placeholder("player", match.group(0))


def _redact_host(match: re.Match[str]) -> str:
    """Replace a matched host name with a stable placeholder."""
    return get_placeholder("host", match.group(0).lower())


def _redact_local_host(match: re.Match[str]) -> str:
    """Replace the name of a matched host on a home network, keeping its domain."""
    return get_placeholder("host", match.group(1).lower()) + match.group(2)


def _redact_entity(match: re.Match[str]) -> str:
    """Replace the name of a matched Home Assistant entity, keeping its domain."""
    return f"{match.group(1)}.{get_placeholder('entity', match.group(2))}"


def _redact_ip(match: re.Match[str]) -> str:
    """Replace a matched IP address candidate, keeping localhost and invalid candidates."""
    candidate = match.group(0)
    try:
        ip_address = ipaddress.ip_address(candidate)
    except ValueError:
        # not an actual IP address (e.g. a timestamp or MAC address lookalike)
        return candidate
    if ip_address.is_loopback or ip_address.is_unspecified:
        return candidate
    return "<redacted-ip>"
