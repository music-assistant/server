"""Tests for the always-on diagnostics facility."""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.auth import Scope, User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import ProviderSharing
from music_assistant_models.media_items import (
    Artist,
    ProviderMapping,
    Track,
    UniqueList,
)
from music_assistant_models.player_control import PlayerControl

from music_assistant.constants import (
    CONF_PLAYERS,
    CONF_POWER_CONTROL,
    CONF_POWER_CONTROL_CUTS_POWER,
)
from music_assistant.controllers.diagnostics import DiagnosticsController
from music_assistant.helpers.diagnostics import (
    LOG_PAUSE_SECONDS,
    LOG_RING_MAXLEN,
    MAX_EXCEPTION_FINGERPRINTS,
    DiagnosticsLogHandler,
    PersonalData,
    get_placeholder,
    install_diagnostics_log_handler,
    sanitize_data,
    sanitize_log,
    sanitize_text,
)
from music_assistant.helpers.json import json_dumps
from tests.common import MockProvider, attach_mock, mock_player_mass, set_music_source_access

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


@pytest.mark.parametrize(
    ("raw", "must_not_contain", "must_contain"),
    [
        # home directories
        ("error in /Users/johndoe/.musicassistant/file", ["johndoe"], ["~/.musicassistant"]),
        ("error in /home/johndoe/music-assistant/data", ["johndoe"], ["~"]),
        (r"error in C:\Users\johndoe\AppData", ["johndoe"], ["~"]),
        # media file paths reveal library content
        (
            "failed to open /media/Pink Floyd/The Wall/01 - In The Flesh.flac",
            ["Pink Floyd", "The Wall", "In The Flesh"],
            [".flac", "<path-"],
        ),
        ("cannot read Highway to Hell.mp3", ["Highway", "Hell"], [".mp3", "<path-"]),
        ("failed: '01 - In The Flesh.flac' not found", ["In The Flesh"], ["failed:", "not found"]),
        # URL credentials and query strings
        (
            "GET http://admin:hunter2@192.168.1.10/api?token=s3cr3t&x=1",
            ["admin:hunter2", "s3cr3t", "192.168.1.10"],
            ["<redacted>@", "<redacted-query>"],
        ),
        # query strings on relative request paths (e.g. OAuth callbacks)
        (
            "GET /callback?code=s3cr3tcode&state=abc failed",
            ["s3cr3tcode"],
            ["/callback?<redacted-query>", "failed"],
        ),
        # secret assignments in all common shapes
        ("password=hunter2", ["hunter2"], ["password=<redacted>"]),
        ('"api_key": "abc-def-123"', ["abc-def-123"], ["<redacted>"]),
        ("Authorization: Bearer SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV", ["SflKxwRJ"], ["<redacted>"]),
        (
            "token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.SflKxwRJSMeKKF2QT4fwpM",
            ["eyJhbGci"],
            ["<redacted-token>"],
        ),
        # long token blobs
        ("blob A1b2C3d4E5f6A1b2C3d4E5f6A1b2C3d4E5f6", ["A1b2C3d4"], ["<redacted-token>"]),
        # e-mail addresses
        (
            "user john.doe+spam@example.com failed",
            ["john.doe", "example.com"],
            ["<redacted-email>"],
        ),
        # IP addresses (loopback stays)
        ("connect to 192.168.1.100 failed", ["192.168.1.100"], ["<redacted-ip>"]),
        ("connect to 2001:db8:85a3::8a2e:370:7334 failed", ["2001:db8"], ["<redacted-ip>"]),
        ("listening on 127.0.0.1 and ::1", [], ["127.0.0.1", "::1"]),
        ("connection.20:F8:3B:09:03:E2 closed", ["20:F8:3B"], ["<mac-"]),
        ("device 20-f8-3b-09-03-e2 offline", ["20-f8-3b"], ["<mac-"]),
        ("scan done at 01:06:02 (took 12:34:56)", [], ["01:06:02", "12:34:56"]),
        # MAC addresses inside player ids and other names
        ("player ap20f83b0903e2 left", ["20f83b0903e2"], ["player ap<mac-", "left"]),
        ("player up20f83b0903e2 left", ["20f83b0903e2"], ["player up<mac-"]),
        ("RINCON_20F83B0903E201400 left", ["20F83B0903E2"], ["RINCON_<mac-"]),
        ("device 20f83b0903e2 left", ["20f83b0903e2"], ["device <mac-", "left"]),
        ("GET /20%3AF8%3A3B%3A09%3A03%3AE2/x", ["20%3AF8"], ["<mac-"]),
        ("item 202612241530 at 0x55ec20f83b09", [], ["202612241530", "0x55ec20f83b09"]),
        # cookies, also those a captured message cuts off
        (
            "bad header ' SID=abc; HSID=def; SSID=ghi; APISID=jk",
            ["abc", "def", "ghi", "jk"],
            ["bad header", "<redacted-cookies>"],
        ),
        ("Accept: image/webp,*/*;q=0.8,a/b;q=0.7;x=1", [], ["*/*;q=0.8,a/b;q=0.7;x=1"]),
        ("password='hunter2 and mo", ["hunter2", "and mo"], ["password=<redacted>"]),
        # names a failed sign-in or a device reports
        ("Login failed for username 'alice'", ["alice"], ["<redacted-username>"]),
        (
            "no answer from 'Alices Bedroom._googlecast._tcp.local.'",
            ["Alices", "Bedroom"],
            ["<device-", "._googlecast._tcp.local."],
        ),
        (
            "[[Den] Alices Hub(192.168.1.10):8009] Failed to connect",
            ["Alices", "Den", "192.168.1.10"],
            ["[<player-", "(<redacted-ip>):8009] Failed to connect"],
        ),
        (
            "[client] non-compliant client Alices Room (Cast) (Google Inc.): old state",
            ["Alices", "Room"],
            ["[client] non-compliant client <player-", "(Cast) (Google Inc.): old state"],
        ),
        (
            "non-compliant client Hall (ESPHome alices-hall, software 1.0): old state",
            ["Hall", "alices-hall"],
            ["(ESPHome <player-", ", software 1.0): old state"],
        ),
        # hosts of a home network, and the one of Home Assistant
        ("connect to alices-nas.local:445", ["alices-nas"], ["<host-", ".local:445"]),
        ("connect to nas.alice.lan failed", ["nas.alice"], ["<host-", ".lan failed"]),
        ("wss://ha.alice.example:8123/api", ["alice"], ["wss://<host-", ":8123/api"]),
        ("http://alices-nas.local:8000/a", ["alices-nas"], ["http://<host-", ".local:8000/a"]),
        ("http://bob:pw@alices-nas.lan/a", ["bob", "alices-nas"], ["@<host-", ".lan/a"]),
        ("http://homeassistant.local:8123", [], ["http://homeassistant.local:8123"]),
        ("await self.local() in asyncio.home", [], ["self.local()"]),
        # Home Assistant entities
        ("media_player.alices_room is gone", ["alices_room"], ["media_player.<entity-"]),
        (
            "GET /api/media_player_proxy/media_player.alices_room failed",
            ["alices_room"],
            ["GET /api/media_player_proxy/media_player.<entity-", "> failed"],
        ),
        ('File "models/media_player.py", line 1', [], ['File "models/media_player.py", line 1']),
        # folders of the library, and network shares
        ("cannot scan /media/Alice Music/Pink Floyd", ["Alice", "Floyd"], ["/media/<path-"]),
        ("cannot scan '/mnt/Alice's Music'", ["Alice", "Music"], ["'/mnt/<path-"]),
        ("{'path': '/mnt/Abba'} is: gone", ["Abba"], ["{'path': '/mnt/<path-", ">'} is: gone"]),
        ("moved '/mnt/Abba' to '/mnt/Muse'", ["Abba", "Muse"], ["'/mnt/<path-", "' to '/mnt/<"]),
        ("mount //nas/alice failed", ["nas", "alice"], ["mount //<share-", "failed"]),
        ("mount smb://nas/alice failed", ["nas", "alice"], ["mount smb://<share-", "failed"]),
        ("mount //nas/Alices Own Music failed", ["Alices", "Own"], ["//<share-", "> failed"]),
        ("mount smb://nas/Alices Own Music failed", ["Alices", "Own"], ["//<share-", "> failed"]),
        (
            "rejected //bob:pw@nas/Alices%20Music: no",
            ["bob", "pw", "Alices"],
            ["//<share-", ": no"],
        ),
        (
            "mount: mounting //nas/Alices own music on /data/mounts/x failed: Permission denied",
            ["Alices", "own"],
            ["mounting //<share-", "> on /data/mounts/x failed: Permission denied"],
        ),
        (
            "mount.nfs: access denied by server while mounting nas:/export/Alices own music",
            ["nas", "Alices", "own"],
            ["access denied by server while mounting <share-"],
        ),
        (
            "Unable to resolve alicesnas, make sure the address is resolvable.",
            ["alicesnas"],
            ["Unable to resolve <host-", ">, make sure"],
        ),
        (
            "Mounting alices_music did not finish within 30 seconds",
            ["alices"],
            ["Mounting <share-", "> did not finish within 30 seconds"],
        ),
        (
            "Mounting a CIFS share is not supported on AIX",
            [],
            ["Mounting a CIFS share is not supported on AIX"],
        ),
        ("Error parsing Alice/Song.flac", ["Alice", "Song"], ["Error parsing <path-", ".flac"]),
        ("Error parsing Rock 'n' Roll/A.mp3", ["Rock", "Roll"], ["Error parsing <path-", ".mp3"]),
        ("Error parsing Rockin'/A.mp3", ["Rockin"], ["Error parsing <path-", ".mp3"]),
        (
            "Error processing Pink Floyd/The Wall/02 - Pink Floyd - Hey You.mp3 - No access",
            ["Pink", "Wall", "Hey"],
            ["Error processing <path-", ".mp3 - No access"],
        ),
        (
            "Skipping: 2 folder(s) could not be read (e.g. Pink Floyd (UK)/Scans, Abba)",
            ["Pink", "Scans", "Abba"],
            ["2 folder(s) could not be read (e.g. <path-"],
        ),
        (
            "WebDAV error scanning Pink Floyd/Live 1977: WebDAV connection timeout: "
            "http://nas.example/Pink%20Floyd/Live%201977/",
            ["Pink", "Live", "nas.example"],
            ["WebDAV error scanning <path-", ": WebDAV connection timeout: <path-"],
        ),
        (
            "Error scanning folder Pink Floyd/Live - 1977: no answer: retry",
            ["Pink", "Live", "- 1977"],
            ["Error scanning folder <path-", ": no answer: retry"],
        ),
        (
            "Duplicate name 'Alice's songs' in folder 'Pink Floyd' - ignoring all but the first",
            ["Alice", "songs", "Pink"],
            ["Duplicate name '<path-", "' in folder '<path-", "' - ignoring all but the first"],
        ),
        (
            "Error refreshing album Pink Floyd - Live/1977 - Extra - database is locked",
            ["Pink", "Live", "Extra"],
            ["Error refreshing album <path-", " - database is locked"],
        ),
        (
            "Error refreshing artist Pink Floyd - database is locked",
            ["Pink"],
            ["Error refreshing artist <path-", " - database is locked"],
        ),
        (
            "Skipping deletions for files below unavailable folder(s): Pink Floyd, Abba",
            ["Pink", "Abba"],
            ["below unavailable folder(s): <path-"],
        ),
        (
            "Unable to scan directory /media/a: [Errno 13] Permission denied: 'Pink Floyd'",
            ["Pink"],
            ["Unable to scan directory /media/<path-", "[Errno 13] Permission denied: '<path-"],
        ),
        (
            "Artist folder Pink Floyd can not be read: [Errno 5]",
            ["Pink"],
            ["Artist folder <path-", " can not be read: [Errno 5]"],
        ),
        (
            "Album not found: Pink Floyd/The Wall",
            ["Pink", "Wall"],
            ["Album not found: <path-"],
        ),
        (
            "Analysis failed for filesystem_smb--a1://track/Pink Floyd/Live: Is a directory",
            ["Pink", "Live"],
            ["for filesystem_smb--a1://track/<path-", ": Is a directory"],
        ),
        ("Item not found: https://a.example/v2/albums/1", [], ["https://a.example/v2/albums/1"]),
        ("Album not found: 1234", [], ["Album not found: 1234"]),
        # the account a provider signed in with
        (
            "Successfully logged in to Qobuz as Alice Example",
            ["Alice", "Example"],
            ["Successfully logged in to Qobuz as <account-"],
        ),
        ("[soloist] 10:03:01: logged in as 1234567", ["1234567"], ["logged in as <account-"]),
        ("Connected to Zvuk Music as user 1234567", ["1234567"], ["as user <account-"]),
        ("QQ Music authenticated for uin 1234567", ["1234567"], ["for uin <account-"]),
        # the id of a PTP clock is made of a MAC address
        ("announcing gm=20f83bfffe0903e2 prio1=248", ["20f83b", "0903e2"], ["gm=<mac-", " prio1"]),
        # timestamps and version numbers must survive
        ("at 12:34:56.789 version 1.2.3 happened", [], ["12:34:56.789", "1.2.3"]),
    ],
)
def test_sanitize_text(raw: str, must_not_contain: list[str], must_contain: list[str]) -> None:
    """
    Test the sanitizer against adversarial fixtures.

    :param raw: The raw input text.
    :param must_not_contain: Substrings that may not survive sanitization.
    :param must_contain: Substrings that must be present after sanitization.
    """
    result = sanitize_text(raw)
    for fragment in must_not_contain:
        assert fragment not in result, f"{fragment!r} leaked into {result!r}"
    for fragment in must_contain:
        assert fragment in result, f"{fragment!r} missing from {result!r}"


@pytest.mark.parametrize(
    "folder",
    ["Guns N' Roses", "Guns N' Roses/Live", "Earth, Wind & Fire", "Rock 'n' Roll", "Tyler, the X"],
)
def test_sanitize_text_folder_punctuation(folder: str) -> None:
    """
    Test that an apostrophe or a comma in the name of a folder does not end it.

    :param folder: The folder, relative to the root of the library.
    """
    personal_data = PersonalData(folders=["/data/tunes"])
    relative = get_placeholder("path", folder)
    known = get_placeholder("path", f"/data/tunes/{folder}")
    mounted = "/media/" + get_placeholder("path", f"/media/{folder}")
    for raw, expected in (
        (
            f"Error scanning folder {folder}: no answer",
            f"Error scanning folder {relative}: no answer",
        ),
        (f"Skipping '{folder}' - bad name", f"Skipping '{relative}' - bad name"),
        (
            f"Duplicate name '{folder}' in folder 'A'",
            f"Duplicate name '{relative}' in folder '<path-",
        ),
        (f"cannot scan /media/{folder}: gone", f"cannot scan {mounted}: gone"),
        (f"cannot scan '/media/{folder}' - gone", f"cannot scan '{mounted}' - gone"),
        (f'cannot scan "/media/{folder}"', f'cannot scan "{mounted}"'),
        (f"cannot scan /data/tunes/{folder}: gone", f"cannot scan {known}: gone"),
        (f"cannot scan '/data/tunes/{folder}' - gone", f"cannot scan '{known}' - gone"),
    ):
        assert sanitize_text(raw, personal_data).startswith(expected)
    # the error itself has the name in the quotes that Python picks for it
    warning = f"Unable to scan directory /media/{folder}: [Errno 13] Permission denied: {folder!r}"
    assert sanitize_text(warning, personal_data) == (
        f"Unable to scan directory {mounted}: [Errno 13] Permission denied: "
        + repr(folder).replace(folder, relative)
    )


def test_placeholders_correlate() -> None:
    """Test that one value gets one placeholder, in whatever way a text writes it."""
    placeholder = get_placeholder("mac", "20f83b0903e2")
    for text in (
        "20:F8:3B:09:03:E2",
        "20-f8-3b-09-03-e2",
        "20f83b0903e2",
        "20%3Af8%3A3b%3A09%3A03%3Ae2",
    ):
        assert sanitize_text(text) == placeholder
    assert sanitize_text("ap20f83b0903e2") == f"ap{placeholder}"
    assert sanitize_text("20:F8:3B:09:03:E3") != placeholder


def test_sanitize_text_personal_data() -> None:
    """Test that the names, folders and secrets of an install are replaced."""
    personal_data = PersonalData(
        names={"Kitchen": "<player-1>", "Kitchen Left": "<player-2>", "C++ (den)": "<player-3>"},
        folders=["/data/tunes", "/audiobooks", "https://feed.example/alice"],
        secret_values={"hunter2": "<redacted-password>"},
    )
    for raw, expected in (
        ("Kitchen Left follows Kitchen", "<player-2> follows <player-1>"),
        ("Kitchen's queue, C++ (den)", "<player-1>'s queue, <player-3>"),
        # a name inside another word is not the name
        ("Kitchens", "Kitchens"),
        ("login with hunter2 failed", "login with <redacted-password> failed"),
        # a log can have a name in another case
        ("KITCHEN and kitchen went", "<player-1> and <player-1> went"),
    ):
        assert sanitize_text(raw, personal_data) == expected
    # the Turkish dotless i equals an i to a pattern, but not to casefold()
    turkish = PersonalData(names={"Mini": "<player-4>"})
    assert sanitize_text("m\u0131n\u0131 left", turkish) == "<redacted-name> left"
    for url in ("alice", "alice/", "alice/Pink%20Floyd/", "alice?key=secret", "alice/a?key=secret"):
        result = sanitize_text(f"GET https://feed.example/{url} failed", personal_data)
        assert result.startswith("GET <path-")
        assert result.endswith("> failed")
    # a query goes as a whole, also when it holds a password that is replaced on its own
    for raw, expected in (
        (
            "https://a.example/x?p=hunter2&id=xyz failed",
            "https://a.example/x?<redacted-query> failed",
        ),
        (
            "https://a.example/hunter2/x?id=xyz",
            "https://a.example/<redacted-password>/x?<redacted-query>",
        ),
        ("GET /x?p=hunter2&id=xyz failed", "GET /x?<redacted-query> failed"),
        ("GET /x?hunter2&id=xyz failed", "GET /x?<redacted-query> failed"),
    ):
        assert sanitize_text(raw, personal_data) == expected
    assert "xyz" not in sanitize_text("https://feed.example/alice?p=hunter2&id=xyz", personal_data)
    # the reason between a path and the same path in quotes stays
    path = get_placeholder("path", "/data/tunes/X")
    assert sanitize_text(
        "Unable to scan directory /data/tunes/X: [Errno 13] Permission denied: '/data/tunes/X'",
        personal_data,
    ) == (f"Unable to scan directory {path}: [Errno 13] Permission denied: '{path}'")
    # a folder right below the root stays, without what is in it
    path = get_placeholder("path", "/audiobooks/Stephen King")
    assert sanitize_text(
        "Unable to scan directory /audiobooks/Stephen King: gone: '/audiobooks/Stephen King'",
        personal_data,
    ) == (f"Unable to scan directory /audiobooks/{path}: gone: '/audiobooks/{path}'")
    assert sanitize_text("cannot read /audiobooks: gone", personal_data) == (
        "cannot read /audiobooks: gone"
    )
    folder = sanitize_text("cannot scan /data/tunes/Pink Floyd/The Wall: gone", personal_data)
    assert folder.startswith("cannot scan <path-")
    assert folder.endswith(": gone")
    assert "Floyd" not in folder
    assert "Wall" not in folder
    assert sanitize_text("/data/tunesmith", personal_data) == "/data/tunesmith"
    assert sanitize_data({"Kitchen": ["Kitchen"]}, personal_data) == {"<player-1>": ["<player-1>"]}


def test_sanitize_text_code_paths() -> None:
    """Test that absolute code paths are rewritten to be relative to the app root."""
    raw = 'File "/opt/venv/lib/python3.13/site-packages/aiohttp/web.py", line 12'
    assert "/opt/venv" not in sanitize_text(raw)
    assert 'File "aiohttp/web.py", line 12' in sanitize_text(raw)
    raw = 'File "/opt/app/music_assistant/controllers/music.py", line 5'
    assert "/opt/app" not in sanitize_text(raw)
    assert 'File "music_assistant/controllers/music.py", line 5' in sanitize_text(raw)


def test_sanitize_log() -> None:
    """A log is sanitized as a whole, with every record and its time in place."""
    name, placeholder = "Alices Den", get_placeholder("player", "Alices Den")
    log = (
        "the end of an older record of Alices Den\n"
        f"2026-12-24 10:00:00.001 INFO (MainThread) [music_assistant.{name}] {name} left\n"
        "2026-12-24 10:00:00.002 ERROR (Thread-5 (run)) [music_assistant] it broke\n"
        "Traceback (most recent call last):\n"
        f"RuntimeError: {name} is at 192.168.1.20\n"
        f"2026-12-24 10:00:00.003 INFO (MainThread) [music_assistant.{name}] {name} left\n"
    )

    assert sanitize_log(log, PersonalData(names={name: placeholder})) == log.replace(
        name, placeholder
    ).replace("192.168.1.20", "<redacted-ip>")


def test_sanitize_log_pauses() -> None:
    """The work on a long log is interrupted by pauses, in which the event loop can run."""
    log = "".join(
        f"2026-12-24 10:00:00.001 INFO (MainThread) [music_assistant] message {number}\n"
        for number in range(3)
    )

    with (
        patch("music_assistant.helpers.diagnostics.LOG_WORK_SECONDS", 0),
        patch("music_assistant.helpers.diagnostics.time.sleep") as sleep,
    ):
        assert sanitize_log(log) == log

    assert sleep.call_count >= 3
    sleep.assert_called_with(LOG_PAUSE_SECONDS)


def test_sanitize_data_recurses() -> None:
    """Test that sanitize_data sanitizes string values in nested structures."""
    data: dict[str, Any] = {
        "outer": [{"msg": "password=hunter2"}, "mail me at a@b.com"],
        "count": 42,
        "flag": True,
        "point": (1, "b@c.com"),
        "/home/marcel/Music/secret song.mp3": "path as key",
    }
    result = sanitize_data(data)
    assert result["outer"][0]["msg"] == "password=<redacted>"
    assert "a@b.com" not in result["outer"][1]
    assert result["count"] == 42
    assert result["flag"] is True
    assert result["point"] == (1, "<redacted-email>")
    # dict keys must be sanitized too
    assert not any("secret song" in key for key in result)


def _emit_exception(handler: DiagnosticsLogHandler, message: str = "it broke") -> None:
    """Raise a ValueError and emit it as an exception log record to the given handler."""
    logger = logging.getLogger("test.diagnostics")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        raise ValueError("boom")  # noqa: TRY301 - simulates a failure
    except ValueError:
        logger.exception(message)
    finally:
        logger.removeHandler(handler)


def test_exception_aggregation() -> None:
    """Test that repeated exceptions aggregate on one fingerprint with count."""
    handler = DiagnosticsLogHandler()
    _emit_exception(handler)
    _emit_exception(handler)
    _, exceptions = handler.snapshot()
    assert len(exceptions) == 1
    entry = exceptions[0]
    assert entry.count == 2
    assert entry.exc_type == "ValueError"
    assert entry.logger_name == "test.diagnostics"
    assert "ValueError: boom" in entry.render_traceback()
    assert entry.last_seen >= entry.first_seen


def test_exception_lru_bound() -> None:
    """Test that the exception aggregation stays bounded (LRU eviction)."""
    handler = DiagnosticsLogHandler()
    for index in range(MAX_EXCEPTION_FINGERPRINTS + 20):
        # unique exception type per iteration -> unique fingerprint
        exc_type = type(f"CustomError{index}", (Exception,), {})
        try:
            raise exc_type("boom")  # noqa: TRY301 - simulates a failure
        except Exception:  # noqa: BLE001 - catches the type made just above
            record = logging.LogRecord(
                "test", logging.ERROR, __file__, 1, "failed", None, sys.exc_info()
            )
            handler.emit(record)
    _, exceptions = handler.snapshot()
    assert len(exceptions) == MAX_EXCEPTION_FINGERPRINTS


def test_log_ring_bound_and_level() -> None:
    """Test that the log ring is bounded and only captures WARNING and above."""
    handler = DiagnosticsLogHandler()
    logger = logging.getLogger("test.diagnostics.ring")
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        logger.info("not captured")
        for index in range(LOG_RING_MAXLEN + 50):
            logger.warning("warning %s", index)
    finally:
        logger.removeHandler(handler)
    records, _ = handler.snapshot()
    assert len(records) == LOG_RING_MAXLEN
    assert all(record.level == "WARNING" for record in records)
    assert records[-1].message == f"warning {LOG_RING_MAXLEN + 49}"


def test_emit_never_raises() -> None:
    """Test that a poisoned log record cannot break the capture handler."""
    handler = DiagnosticsLogHandler()
    # args/format mismatch makes record.getMessage() raise
    record = logging.LogRecord("test", logging.ERROR, __file__, 1, "%d", ("nan",), None)
    handler.emit(record)  # must not raise


def test_emit_does_no_sanitization_work() -> None:
    """Test that the always-on capture path never invokes the (expensive) sanitizer."""
    handler = DiagnosticsLogHandler()
    with patch("music_assistant.helpers.diagnostics.sanitize_text") as mock_sanitize:
        _emit_exception(handler)
        mock_sanitize.assert_not_called()


def test_emit_does_no_disk_io() -> None:
    """Test that capturing an exception never reads source files (linecache)."""
    handler = DiagnosticsLogHandler()
    try:
        raise ValueError("boom")  # noqa: TRY301 - simulates a failure
    except ValueError:
        record = logging.LogRecord(
            "test.diagnostics", logging.ERROR, __file__, 1, "it broke", None, sys.exc_info()
        )
    # emit directly: routing through a logger would also invoke unrelated handlers
    # (e.g. pytest's own log capture) whose formatting does read source files
    with (
        patch("linecache.getline", side_effect=AssertionError("linecache hit on emit")),
        patch("linecache.updatecache", side_effect=AssertionError("linecache hit on emit")),
    ):
        handler.emit(record)
    _, exceptions = handler.snapshot()
    assert len(exceptions) == 1


def test_install_diagnostics_log_handler_idempotent() -> None:
    """Test that installing the capture handler twice returns the same instance."""
    handler = install_diagnostics_log_handler()
    try:
        assert install_diagnostics_log_handler() is handler
        assert logging.getLogger().handlers.count(handler) == 1
    finally:
        logging.getLogger().removeHandler(handler)


async def test_get_report(mass: MusicAssistant) -> None:
    """
    Test the full report: shape, bounded size, sanitization and JSON serializability.

    :param mass: Full Music Assistant test instance.
    """
    logging.getLogger("music_assistant.test").warning("test warning for the ring")
    # device identifiers embedded in logger names must be redacted too
    logging.getLogger("aiosendspin.server.connection.20:F8:3B:09:03:E2").warning("closed")
    try:
        raise RuntimeError("report traceback probe")  # noqa: TRY301 - simulates a failure
    except RuntimeError:
        logging.getLogger("music_assistant.test").exception("probe failed")
    report = await mass.diagnostics.get_report()
    assert report["schema_version"] == 11
    assert "redaction_notice" in report
    assert report["system"]["python_version"]
    assert report["system"]["unsupported_install"] is True
    assert report["system"]["bundled_app_vars"] is False
    assert report["system"]["build_info"] is None
    assert report["system"]["counts"]["threads"] > 0
    # child process counts by name (a dict on Linux, None where /proc is unavailable)
    assert "child_processes" in report["system"]["counts"]
    assert isinstance(report["install"]["providers"], list)
    assert isinstance(report["install"]["library"]["tracks"], int)
    assert isinstance(report["exceptions"], list)
    assert any(
        entry["type"] == "RuntimeError" and "report traceback probe" in entry["traceback"]
        for entry in report["exceptions"]
    )
    # streams controller contributes its section through the get_diagnostics hook
    assert "active_output_streams" in report["sections"]["core.streams"]
    assert "ffmpeg_version" in report["sections"]["core.streams"]
    # core controllers each contribute their own section
    assert "db_schema_version" in report["sections"]["core.music"]
    assert "by_state" in report["sections"]["core.player_queues"]
    assert "players_synced" in report["sections"]["core.players"]
    assert "by_status" in report["sections"]["core.tasks"]
    assert "db_size_mb" in report["sections"]["core.cache"]
    assert "mount_backends" in report["sections"]["core.storage"]
    # a fresh server has no rate correction for its timeline clock, and no estimate yet
    assert report["sections"]["core.timeline_clock"] == {
        "active_rate_ppb": 0,
        "stored_rate_ppb": None,
        "estimated_rate_ppb": None,
    }
    # the event loop watchdog runs once the server has started
    assert report["sections"]["core.loop_watchdog"]["threshold_ms"] == 500
    assert isinstance(report["sections"]["core.loop_watchdog"]["stalls"], dict)
    # log tail is opt-in
    assert "log_tail" not in report
    report_with_tail = await mass.diagnostics.get_report(include_log_tail=True)
    messages = [record["message"] for record in report_with_tail["log_tail"]]
    assert "test warning for the ring" in messages
    loggers = [record["logger"] for record in report_with_tail["log_tail"]]
    assert f"aiosendspin.server.connection.{get_placeholder('mac', '20f83b0903e2')}" in loggers
    # the whole report must be JSON serializable and stay small
    assert len(json_dumps(report_with_tail)) < 100_000


async def test_report_holds_no_personal_data(mass: MusicAssistant) -> None:
    """
    Test that every part of the report goes without the names of this install.

    :param mass: Full Music Assistant test instance.
    """
    name = "Alices Bedroom"
    mass.config.set(f"{CONF_PLAYERS}/some_player", {"name": name})
    logging.getLogger(f"music_assistant.{name}").warning("%s left", name)
    try:
        raise RuntimeError(f"{name} broke")  # noqa: TRY301 - simulates a failure
    except RuntimeError:
        logging.getLogger("music_assistant.test").exception("Lost %s", name)
    unregister = [
        mass.diagnostics.register_section("names", lambda: {name: [name]}),
        mass.diagnostics.register_section("failing", MagicMock(side_effect=ValueError(name))),
    ]
    try:
        report = await mass.diagnostics.get_report(include_log_tail=True)
    finally:
        for callback in unregister:
            callback()
        mass.config.remove(f"{CONF_PLAYERS}/some_player")

    placeholder = get_placeholder("player", name)
    assert name not in json_dumps(report)
    assert f"{placeholder} left" in [record["message"] for record in report["log_tail"]]
    assert any(f"{placeholder} broke" in entry["traceback"] for entry in report["exceptions"])
    assert report["sections"]["names"] == {placeholder: [placeholder]}
    assert report["sections"]["failing"] == {"error": f"ValueError: {placeholder}"}


@pytest.mark.parametrize("rotated", [False, True])
async def test_get_log(
    mass: MusicAssistant, caplog: pytest.LogCaptureFixture, rotated: bool
) -> None:
    """
    Test that the log goes without the names of this install, also those that are gone.

    :param mass: Full Music Assistant test instance.
    :param caplog: Pytest fixture that captures the log records.
    :param rotated: Whether the log file starts after the players arrived.
    """
    caplog.set_level(logging.INFO, "music_assistant")
    mass.config.set(f"{CONF_PLAYERS}/known", {"name": "Alices Bedroom"})
    mass.config.set(f"{CONF_PLAYERS}/gone", {"name": "Bobs Phone"})
    provider = MockProvider("test_controls")
    control = PlayerControl(
        id="switch.hifi", provider=provider.instance_id, name="Carols Amp (switch.hifi)"
    )
    with patch.object(mass, "get_provider", return_value=provider):
        await mass.players._publish_player(mass.players._create_player("gone"))
        await mass.players.register_player_control(control)
        if rotated:
            caplog.clear()
        await mass.players.remove("gone")
        mass.players.remove_player_control(control.id)
    logger = logging.getLogger("music_assistant.test")
    logger.info("Alices Bedroom and Bobs Phone play, Carols Amp is on")
    logger.info("WebSocket client authenticated as dave")
    logger.info("User Dave Jones requested playback.")
    logger.info("Password changed for user dave, switch.hifi is off, Dave Jones left")
    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03d %(levelname)s (%(threadName)s) [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    Path(mass.storage_path, "musicassistant.log").write_text(
        "".join(f"{formatter.format(record)}\n" for record in caplog.records)
    )

    log = await mass.diagnostics.get_log()

    names = ("Alices Bedroom", "Bobs Phone", "Carols Amp")
    alice, bob, carol = (get_placeholder("player", name) for name in names)
    assert f"{alice} and {bob} play, {carol} is on" in log
    amp = f"switch.{get_placeholder('entity', 'hifi')}"
    dave, dave_jones = (get_placeholder("user", name) for name in ("dave", "Dave Jones"))
    assert f"Password changed for user {dave}, {amp} is off, {dave_jones} left" in log
    assert not [name for name in (*names, "hifi", "dave", "Dave Jones") if name in log]


async def _seed_library_track(mass: MusicAssistant) -> None:
    """Add a single library track mapped to one (fake) provider instance."""

    def _mapping(item_id: str) -> set[ProviderMapping]:
        return {
            ProviderMapping(
                item_id=item_id,
                provider_domain="prov_a",
                provider_instance="prov_a_inst",
                in_library=True,
            )
        }

    artist = await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name="Census Artist",
            provider_mappings=_mapping("census_artist"),
        )
    )
    await mass.music.tracks.add_item_to_library(
        Track(
            item_id="0",
            provider="library",
            name="Census Track",
            provider_mappings=_mapping("census_track"),
            artists=UniqueList([artist]),
        )
    )


async def test_library_census_ignores_requesting_user_music_sources(
    mass: MusicAssistant,
) -> None:
    """
    Test that the library census reports true totals, not what the requesting admin sees.

    diagnostics/get runs inside the requesting user's context, so a census built from the
    user-scoped library_count() would silently understate the library in support reports.

    :param mass: Full Music Assistant test instance.
    """
    await _seed_library_track(mass)
    unfiltered_census = await mass.diagnostics._census_library()
    # the seeded items live on another member's private source, which the requesting
    # admin may not see; the admin's own source keeps its visible set non-empty
    set_music_source_access(
        mass,
        {
            "prov_a_inst": ProviderAccess(owner="user-b", sharing=ProviderSharing.PRIVATE),
            "prov_b_inst": ProviderAccess(owner="admin", sharing=ProviderSharing.PRIVATE),
        },
    )
    with patch(
        "music_assistant.controllers.music.media.base.get_current_user",
        return_value=User(user_id="admin", username="admin", role=UserRole.ADMIN),
    ):
        census = await mass.diagnostics._census_library()
        # a user-scoped count really does report 0 for the seeded items
        assert await mass.music.artists.library_count() == 0
    assert census["artists"] == 1
    assert census["tracks"] == 1
    # nothing at all may shift when a filtered user is the one asking
    assert census == unfiltered_census


def test_player_census_counts_the_players_clients_can_use() -> None:
    """
    Test that the census counts a player as available when clients can use it.

    That includes a player that is switched off at a power control that cuts its power, and
    leaves out one whose device answers but still has to be set up.
    """
    mass = mock_player_mass()
    control = PlayerControl(
        id="switch.plug", provider="hass", name="Plug", supports_power=True, power_state=False
    )
    # the plug cuts the power of the player, as its setting says
    switched_off = {CONF_POWER_CONTROL: control.id, CONF_POWER_CONTROL_CUTS_POWER: True}
    mass.config.get_player_value = MagicMock(
        side_effect=lambda player_id, key, default=None: (
            switched_off.get(key, default) if player_id == "pl_switched_off" else default
        )
    )
    mass.players.get_player_control = MagicMock(
        side_effect=lambda control_id: control if control_id == control.id else None
    )
    provider = MockProvider("airplay", mass=mass)
    attached = {
        name: attach_mock(provider, name)
        for name in ("ready", "unpaired", "unpaired_too", "switched_off", "away")
    }
    attached["unpaired"][1]._attr_needs_setup = True
    attached["unpaired_too"][1]._attr_needs_setup = True
    attached["switched_off"][1]._attr_available = False
    attached["away"][1]._attr_available = False
    for player, _ in attached.values():
        player.update_state(signal_event=False)
    diagnostics = DiagnosticsController.__new__(DiagnosticsController)
    diagnostics.mass = mass

    census = diagnostics._census_players()

    assert census["total"] == 5
    # the one that is ready and the one that is switched off
    assert census["available"] == 2


async def test_get_recent_exceptions(mass: MusicAssistant) -> None:
    """
    Test the recent exceptions of a logger: its children count, others not, sanitized.

    :param mass: Full Music Assistant test instance.
    """
    for error_type, logger_name, message in (
        (ValueError, "music_assistant.Alice", "first for john.doe@example.com"),
        (KeyError, "music_assistant.Alice.stream", "second"),
        (TypeError, "music_assistant.Alicia", "another logger"),
    ):
        try:
            raise error_type(message)  # noqa: TRY301 - simulates a failure
        except error_type:
            logging.getLogger(logger_name).exception(message)

    exceptions = await mass.diagnostics.get_recent_exceptions(["music_assistant.Alice"], 5)

    assert [(entry["type"], entry["count"]) for entry in exceptions] == [
        ("KeyError", 1),
        ("ValueError", 1),
    ]
    assert exceptions[0]["message"] == "second"
    assert "john.doe@example.com" not in str(exceptions[1]["message"])
    assert str(exceptions[1]["origin"]).endswith("in test_get_recent_exceptions")
    latest = await mass.diagnostics.get_recent_exceptions(["music_assistant.Alice"], 1)
    assert latest == exceptions[:1]


@pytest.mark.parametrize("command", ["diagnostics/get", "diagnostics/get_log"])
async def test_commands_admin_only(mass: MusicAssistant, command: str) -> None:
    """
    Test that the diagnostics API commands are registered with admin-only scope.

    :param mass: Full Music Assistant test instance.
    :param command: The API command.
    """
    handler = mass.command_handlers[command]
    assert handler.required_scope == Scope.SYSTEM_MANAGE


async def test_register_section(mass: MusicAssistant) -> None:
    """
    Test section registration: contribution, duplicates and unregistration.

    :param mass: Full Music Assistant test instance.
    """

    async def async_section() -> dict[str, Any]:
        return {"queued_jobs": 3}

    unregister = mass.diagnostics.register_section("profiler", async_section)
    unregister_sync = mass.diagnostics.register_section("sync_section", lambda: {"value": 1})
    with pytest.raises(ValueError, match="already registered"):
        mass.diagnostics.register_section("profiler", async_section)
    report = await mass.diagnostics.get_report()
    assert report["sections"]["profiler"] == {"queued_jobs": 3}
    assert report["sections"]["sync_section"] == {"value": 1}
    unregister()
    unregister_sync()
    report = await mass.diagnostics.get_report()
    assert "profiler" not in report["sections"]
    assert "sync_section" not in report["sections"]
    # a stale unregister handle must not remove a newer registration with the same name
    mass.diagnostics.register_section("profiler", lambda: {"value": 2})
    unregister()
    report = await mass.diagnostics.get_report()
    assert report["sections"]["profiler"] == {"value": 2}


async def test_provider_section_names_domain(mass: MusicAssistant) -> None:
    """
    Test that a provider section is named by the provider's domain and instance id.

    :param mass: Full Music Assistant test instance.
    """

    class ConvertedSource:
        domain = "filesystem_local"
        instance_id = "filesystem_smb--fyQZakP3"

        async def get_diagnostics(self) -> dict[str, Any]:
            return {"value": 1}

    with patch.object(
        type(mass), "providers", new_callable=PropertyMock, return_value=[ConvertedSource()]
    ):
        report = await mass.diagnostics.get_report()
    assert report["sections"]["provider.filesystem_local.filesystem_smb--fyQZakP3"] == {"value": 1}


async def test_section_failure_isolation(mass: MusicAssistant) -> None:
    """
    Test that a broken or slow section cannot break the report.

    :param mass: Full Music Assistant test instance.
    """

    def broken_section() -> dict[str, Any]:
        raise RuntimeError("contributor exploded with secret password=hunter2")

    async def slow_section() -> dict[str, Any]:
        await asyncio.sleep(30)
        return {}

    unregister_broken = mass.diagnostics.register_section("broken", broken_section)
    unregister_slow = mass.diagnostics.register_section("slow", slow_section)
    try:
        with patch("music_assistant.controllers.diagnostics.SECTION_TIMEOUT", 0.1):
            report = await mass.diagnostics.get_report()
        assert "hunter2" not in report["sections"]["broken"]["error"]
        assert "RuntimeError" in report["sections"]["broken"]["error"]
        assert "error" in report["sections"]["slow"]
        # healthy sections are unaffected
        assert "core.streams" in report["sections"]
    finally:
        unregister_broken()
        unregister_slow()


async def test_register_section_own_timeout(mass: MusicAssistant) -> None:
    """
    Test that a section registered with its own timeout is not bound by the default one.

    :param mass: Full Music Assistant test instance.
    """

    async def slow_but_allowed() -> dict[str, Any]:
        await asyncio.sleep(0.3)
        return {"done": True}

    unregister = mass.diagnostics.register_section("slow_allowed", slow_but_allowed, timeout=5)
    try:
        with patch("music_assistant.controllers.diagnostics.SECTION_TIMEOUT", 0.1):
            report = await mass.diagnostics.get_report()
        assert report["sections"]["slow_allowed"] == {"done": True}
    finally:
        unregister()


async def test_memory_info_split(mass: MusicAssistant) -> None:
    """
    Test that the memory figures carry the resident split where the platform provides it.

    :param mass: Full Music Assistant test instance.
    """
    report = await mass.diagnostics.get_report()
    memory = report["system"]["memory"]
    if "rss_mb" not in memory:
        # no /proc on this platform, only the peak figure is available
        assert memory["peak_rss_mb"] > 0
        return
    assert memory["rss_mb"] > 0
    for key in ("rss_anon_mb", "rss_file_mb", "rss_shmem_mb", "cgroup_reported_mb"):
        assert key in memory
    assert memory["rss_anon_mb"] is None or memory["rss_anon_mb"] <= memory["rss_mb"]


async def test_section_sanitization(mass: MusicAssistant) -> None:
    """
    Test that section content is sanitized in depth.

    :param mass: Full Music Assistant test instance.
    """
    unregister = mass.diagnostics.register_section(
        "leaky", lambda: {"nested": ["mail a@b.com", {"file": "/music/Artist/song.flac"}]}
    )
    try:
        report = await mass.diagnostics.get_report()
        leaky = json_dumps(report["sections"]["leaky"])
        assert "a@b.com" not in leaky
        assert "Artist" not in leaky
    finally:
        unregister()


async def test_no_background_work(mass: MusicAssistant) -> None:
    """
    Test that the diagnostics facility schedules no background work of its own.

    :param mass: Full Music Assistant test instance.
    """
    assert isinstance(mass.diagnostics, DiagnosticsController)
    assert not [task for task in mass._tracked_tasks if "diagnostics" in task.lower()]
    assert not [timer for timer in mass._tracked_timers if "diagnostics" in timer.lower()]
