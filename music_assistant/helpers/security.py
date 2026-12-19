"""Security utilities for input validation."""

from __future__ import annotations

import fcntl
import os
import sys
from pathlib import Path
from typing import Any

from music_assistant_models.errors import MediaNotFoundError

from music_assistant.constants import ENCRYPT_SUFFIX


def is_safe_path(path: str, base_path: str | None = None) -> bool:
    """
    Check if path is free from path traversal components.

    :param path: The path to validate.
    :param base_path: If given, additionally require that path (resolved against
        base_path when relative) stays inside this base directory.
    """
    norm_path = os.path.normpath(path)
    if norm_path.startswith("..") or "/../" in norm_path or "\\..\\" in norm_path:
        return False
    if base_path is None:
        return True
    # Purely lexical containment check: no filesystem IO, so safe to call on the event loop.
    norm_base = os.path.normpath(base_path)
    if not Path(norm_path).is_absolute():
        norm_path = os.path.normpath(os.path.join(norm_base, norm_path))
    try:
        return os.path.commonpath((norm_base, norm_path)) == norm_base
    except ValueError:
        # commonpath raises for paths on different (Windows) drives
        return False


def real_path_of_fd(fd: int) -> str:
    """
    Return where the file of an open descriptor lies, with its symlinks resolved.

    Unlike os.path.realpath on its path, this names the file that was actually opened, also
    when its path was changed or re-pointed afterwards. NOT async friendly.

    :param fd: The open file descriptor.
    """
    if sys.platform == "darwin":
        # 1024 is MAXPATHLEN, the buffer size F_GETPATH writes the path into
        return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
    return str(Path(f"/proc/self/fd/{fd}").readlink())


def check_real_path(real_base_path: str, path: str, translation_owner: str | None = None) -> None:
    """
    Raise when a path, with its symlinks resolved, lies outside a folder. NOT async friendly.

    :param real_base_path: The folder, with its symlinks resolved.
    :param path: The absolute path to check.
    :param translation_owner: The namespace whose strings explain the refusal, None for the
        common ones.
    :raises MediaNotFoundError: If the path lies outside the folder.
    """
    if not is_safe_path(os.path.realpath(path), real_base_path):
        raise path_outside_folder_error(path, translation_owner)


def open_real_path(
    real_base_path: str,
    path: str,
    flags: int = os.O_RDONLY,
    translation_owner: str | None = None,
) -> int:
    """
    Open a path for reading like os.open, if it really lies inside a folder. NOT async friendly.

    The check runs on the file that was opened, so reading through the returned descriptor
    reads that file, also when the path changes afterwards. The caller closes it.

    :param real_base_path: The folder, with its symlinks resolved.
    :param path: The absolute path to open.
    :param flags: The flags for os.open, e.g. with os.O_DIRECTORY to list a folder.
    :param translation_owner: The namespace whose strings explain a refusal, None for the
        common ones.
    :raises MediaNotFoundError: If the path lies outside the folder.
    """
    try:
        fd = os.open(path, flags)
    except OSError:
        # a path leading outside is refused as such, also when its target can not be opened
        check_real_path(real_base_path, path, translation_owner)
        raise
    try:
        inside = is_safe_path(real_path_of_fd(fd), real_base_path)
    except BaseException:
        os.close(fd)
        raise
    if not inside:
        os.close(fd)
        raise path_outside_folder_error(path, translation_owner)
    return fd


def path_outside_folder_error(
    path: str, translation_owner: str | None = None
) -> MediaNotFoundError:
    """
    Return the error for a path a source refuses to read because it lies outside its folder.

    :param path: The path as requested, or its absolute form; never where a symlink in it leads.
    :param translation_owner: The namespace whose strings explain the refusal, None for the
        common ones.
    """
    return MediaNotFoundError(
        f"{path} lies outside the folder of this source",
        translation_key="path_outside_folder",
        translation_owner=translation_owner,
        translation_args=[path],
    )


def has_control_chars(value: str) -> bool:
    """Check if value contains a CR, LF, NUL or any other C0 control character."""
    return any(ord(char) < 0x20 for char in value)


def contains_encrypted_value(value: Any) -> bool:
    """Check if value is, or holds in a nested list or dict, an encrypted config string."""
    if isinstance(value, str):
        return value.startswith(ENCRYPT_SUFFIX)
    if isinstance(value, dict):
        return any(contains_encrypted_value(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_encrypted_value(item) for item in value)
    return False
