"""Room correction profiles: named corrections a player plays as its first DSP stage."""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import shutil
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.errors import InvalidDataError

from music_assistant.helpers.datetime import LOCAL_TIMEZONE, from_utc_timestamp, utc_timestamp
from music_assistant.helpers.dsp import TRUE_STEREO_IR_CHANNELS
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.security import is_safe_path

from .constants import (
    CORRECTION_FILENAME,
    CORRECTION_MAX_S,
    PROFILE_FILENAME,
    PROFILE_FORMAT_VERSION,
    ROOM_FILENAME,
)
from .models import StoredProfile

if TYPE_CHECKING:
    from .models import ProfileDetails, StoredRoom

PROFILE_ID_RE: Final = re.compile(r"[0-9a-f]{16}")
# afir takes one impulse response per channel, one for every channel, or four true stereo paths
CORRECTION_CHANNELS: Final = (1, 2, 4)
EQUALIZER_APO_TYPES: Final = {"peak": "PK", "low_shelf": "LSC", "high_shelf": "HSC"}


class ProfileStore:
    """The stored profiles, kept in memory so a stream never waits on the disk to find one."""

    def __init__(self, profiles_dir: str) -> None:
        """
        Initialize the store.

        :param profiles_dir: The folder that holds one folder per profile.
        """
        self.profiles_dir = profiles_dir
        self._index: dict[str, StoredProfile] = {}
        # keeps a rename or an update from writing a folder a delete is removing
        self._files_lock = asyncio.Lock()

    async def load(self) -> dict[str, str]:
        """
        Read every stored profile, returning why each other entry of the folder is skipped.

        :raises OSError: When the folder cannot be listed.
        """
        self._index, skipped = await asyncio.to_thread(_read_profiles, self.profiles_dir)
        return skipped

    def get(self, profile_id: str | None) -> StoredProfile | None:
        """Return a profile, None when there is no such profile."""
        return self._index.get(profile_id) if profile_id else None

    def session_ids(self) -> set[str]:
        """Return the measurements the profiles were saved from."""
        return {profile.session_id for profile in self._index.values()}

    def session_player_ids(self, session_id: str) -> set[str]:
        """Return the players of the profiles saved from a measurement."""
        return {
            profile.player_id
            for profile in self._index.values()
            if profile.session_id == session_id
        }

    def player_profiles(self, player_id: str) -> list[StoredProfile]:
        """Return the profiles of a player, newest first."""
        return sorted(
            (profile for profile in self._index.values() if profile.player_id == player_id),
            key=lambda profile: profile.created_at,
            reverse=True,
        )

    def correction_path(self, profile_id: str) -> str:
        """Return the file that holds the correction taps of a profile."""
        profile = self._index.get(profile_id)
        name = _correction_filename(profile) if profile else CORRECTION_FILENAME
        return os.path.join(self._profile_dir(profile_id), name)

    def room_path(self, profile_id: str) -> str:
        """Return the file that holds the room a profile can be designed again from."""
        return os.path.join(self._profile_dir(profile_id), ROOM_FILENAME)

    async def add(
        self,
        player_id: str,
        name: str,
        details: ProfileDetails,
        correction: bytes,
        room: StoredRoom | None = None,
    ) -> StoredProfile:
        """
        Store a new profile and return it.

        :param player_id: The player the profile belongs to.
        :param name: The name, with the date added when the player has a profile of that name.
        :param details: What the profile plays and the measurement it was saved from.
        :param correction: The correction taps as WAV file contents.
        :param room: What the profile can be designed again from, None when there is nothing.
        """
        profile_id = secrets.token_hex(8)
        created_at = utc_timestamp()
        profile = StoredProfile(
            **vars(details),
            profile_id=profile_id,
            name=self._unique_name(player_id, name, created_at),
            player_id=player_id,
            created_at=created_at,
        )
        folder = self._profile_dir(profile_id)
        try:
            await asyncio.to_thread(_write_profile, folder, profile, correction, room)
        except OSError:
            # half a profile would be skipped with a warning at every start
            await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)
            raise
        self._index[profile_id] = profile
        return profile

    async def update(
        self,
        profile_id: str,
        details: ProfileDetails,
        correction: bytes,
        room: StoredRoom,
        name: str | None = None,
    ) -> StoredProfile:
        """
        Replace what a profile plays and return it.

        :param profile_id: The profile to change.
        :param details: What the profile describes now.
        :param correction: The correction taps as WAV file contents.
        :param room: What the profile can be designed again from.
        :param name: A new name, None to keep the name.
        :raises KeyError: When the profile is deleted, also while it is written.
        """
        async with self._files_lock:
            profile = self._index[profile_id]
            # new taps get a new file, so a stream that plays the profile tells them apart
            revision = profile.correction.revision + 1
            details = replace(details, correction=replace(details.correction, revision=revision))
            if name is None:
                name = profile.name
            else:
                name = self._unique_name(profile.player_id, name, profile.created_at, profile_id)
            await asyncio.to_thread(
                _write_profile,
                self._profile_dir(profile_id),
                replace(profile, **vars(details), name=name),
                correction,
                room,
            )
            # a delete that came in while writing removes the folder once the lock is free
            if profile_id not in self._index:
                raise KeyError(profile_id)
            # a merge that came in while writing writes the player it moved the profile to
            updated = self._index[profile_id] = replace(
                self._index[profile_id], **vars(details), name=name
            )
        return updated

    async def rename(self, profile_id: str, name: str) -> StoredProfile:
        """
        Rename a profile, adding the date when its player has another profile of that name.

        :param profile_id: The profile to rename.
        :param name: The new name.
        :raises KeyError: When the profile is deleted, also while it is written.
        """
        async with self._files_lock:
            profile = self._index[profile_id]
            name = self._unique_name(profile.player_id, name, profile.created_at, profile_id)
            await asyncio.to_thread(
                write_json, self._profile_path(profile_id), replace(profile, name=name).to_dict()
            )
            # a delete that came in while writing removes the folder once the lock is free
            if profile_id not in self._index:
                raise KeyError(profile_id)
            # a merge that came in while writing writes the player it moved the profile to
            renamed = self._index[profile_id] = replace(self._index[profile_id], name=name)
        return renamed

    def forget(self, profile_ids: list[str]) -> list[StoredProfile]:
        """Drop profiles from the index and return them, delete_files removes their folders."""
        return [
            profile for profile_id in profile_ids if (profile := self._index.pop(profile_id, None))
        ]

    def move(self, player_id: str, new_player_id: str) -> list[StoredProfile]:
        """Hand every profile of a player to another one and return them, write stores them."""
        moved = []
        for profile in self.player_profiles(player_id):
            self._index[profile.profile_id] = replace(profile, player_id=new_player_id)
            moved.append(self._index[profile.profile_id])
        return moved

    async def write(self, profile_id: str) -> None:
        """Store the profile.json of a profile as it is by then, unless it is deleted."""
        async with self._files_lock:
            if (profile := self._index.get(profile_id)) is not None:
                await asyncio.to_thread(
                    write_json, self._profile_path(profile_id), profile.to_dict()
                )

    async def delete_files(self, profile_ids: list[str]) -> dict[str, str]:
        """Remove the folders of profiles, returning why each one that is still there stayed."""
        failed: dict[str, str] = {}
        async with self._files_lock:
            for profile_id in profile_ids:
                try:
                    await asyncio.to_thread(_delete_folder, self._profile_dir(profile_id))
                except OSError as err:
                    failed[profile_id] = str(err)
        return failed

    def _profile_path(self, profile_id: str) -> str:
        """Return the profile.json of a profile."""
        return os.path.join(self._profile_dir(profile_id), PROFILE_FILENAME)

    def _profile_dir(self, profile_id: str) -> str:
        """Return the folder of a profile, raising for an id that is not one."""
        path = os.path.join(self.profiles_dir, profile_id)
        if not PROFILE_ID_RE.fullmatch(profile_id) or not is_safe_path(path, self.profiles_dir):
            raise InvalidDataError(f"Invalid room correction profile id: {profile_id!r}")
        return path

    def _unique_name(
        self, player_id: str, name: str, created_at: float, profile_id: str | None = None
    ) -> str:
        """Return the name, with the date (and time when needed) added if the player has it."""
        taken = {
            profile.name
            for profile in self.player_profiles(player_id)
            if profile.profile_id != profile_id
        }
        if name not in taken:
            return name
        moment = from_utc_timestamp(created_at).astimezone(LOCAL_TIMEZONE)
        dated = f"{name} ({moment:%Y-%m-%d})"
        return dated if dated not in taken else f"{name} ({moment:%Y-%m-%d %H:%M:%S})"


def equalizer_apo(profile: StoredProfile) -> str | None:
    """Return the bands of a profile as an Equalizer APO configuration, None when it has none."""
    peq = profile.peq
    # true stereo taps also cross over between the speakers, which no band holds
    if peq is None or profile.correction.channels == TRUE_STEREO_IR_CHANNELS:
        return None
    lines = [f"Preamp: {peq.preamp_db:.2f} dB"]
    number = 0
    for channel, apo_channel in (("ALL", "all"), ("FL", "L"), ("FR", "R")):
        gain = peq.channel_gain_db.get(channel, 0.0)
        bands = [band for band in peq.bands if band.channel == channel]
        if channel != "ALL" and (gain or bands):
            lines.append(f"Channel: {apo_channel}")
            if gain:
                lines.append(f"Preamp: {gain:.2f} dB")
        for band in bands:
            number += 1
            lines.append(
                f"Filter {number}: ON {EQUALIZER_APO_TYPES[band.type]} "
                f"Fc {band.frequency:.2f} Hz Gain {band.gain:.2f} dB Q {band.q:.3f}"
            )
    return "\n".join(lines) + "\n"


def write_json(path: str, data: dict[str, Any]) -> None:
    """Write JSON to a file through a temporary file, so a reader never sees half of it (blocking)."""
    Path(f"{path}.tmp").write_text(json_dumps(data), encoding="utf-8")
    Path(f"{path}.tmp").replace(path)


def _delete_folder(folder: str) -> None:
    """
    Remove a folder with all of its contents that can be removed (blocking).

    :param folder: The folder, which may already be gone.
    :raises OSError: The first error, when a part of the folder is still there.
    """
    errors: list[BaseException] = []
    shutil.rmtree(folder, onexc=lambda _function, _path, err: errors.append(err))
    for err in errors:
        if not isinstance(err, FileNotFoundError):
            raise err


def _read_profiles(profiles_dir: str) -> tuple[dict[str, StoredProfile], dict[str, str]]:
    """Return the usable profiles by id and why each other entry is skipped (blocking)."""
    profiles: dict[str, StoredProfile] = {}
    skipped: dict[str, str] = {}
    if not Path(profiles_dir).is_dir():
        return profiles, skipped
    for folder in Path(profiles_dir).iterdir():
        try:
            profiles[folder.name] = _read_profile(folder)
        except ValueError as err:
            skipped[folder.name] = str(err)
        except Exception as err:  # noqa: BLE001
            # one folder that breaks the reading in another way must not keep the server down
            skipped[folder.name] = f"it could not be read: {err!r}"
    return profiles, skipped


def _read_profile(folder: Path) -> StoredProfile:
    """
    Return the profile a folder holds, one a stream can play and the API can list (blocking).

    :param folder: An entry of the profiles folder.
    :raises ValueError: With the reason, when the entry holds no such profile.
    """
    if not folder.is_dir() or not PROFILE_ID_RE.fullmatch(folder.name):
        raise ValueError("it is not the folder of a profile")
    try:
        stored = json_loads((folder / PROFILE_FILENAME).read_text())
    except OSError as err:
        raise ValueError(f"{PROFILE_FILENAME} cannot be read") from err
    except ValueError as err:
        raise ValueError(f"{PROFILE_FILENAME} is not valid JSON") from err
    if not isinstance(stored, dict):
        raise ValueError(f"{PROFILE_FILENAME} holds no profile")  # noqa: TRY004
    version = stored.get("format_version", PROFILE_FORMAT_VERSION)
    if not isinstance(version, int) or version > PROFILE_FORMAT_VERSION:
        raise ValueError(f"{PROFILE_FILENAME} has format version {version}, newer than this server")
    try:
        profile = StoredProfile.from_dict({**stored, "profile_id": folder.name})
    except (LookupError, ValueError) as err:
        raise ValueError(f"{PROFILE_FILENAME}: {err}") from err
    correction = profile.correction
    if correction.channels not in CORRECTION_CHANNELS:
        raise ValueError(f"{PROFILE_FILENAME} has taps of {correction.channels} channels")
    taps_path = folder / _correction_filename(profile)
    if not taps_path.is_file():
        raise ValueError(f"{CORRECTION_FILENAME} is missing")
    import numpy as np  # noqa: PLC0415
    import soundfile  # noqa: PLC0415

    # afir puts out no audio for taps it cannot read, that hold no frame or that are too long
    try:
        taps = soundfile.info(taps_path)
    except soundfile.LibsndfileError as err:
        raise ValueError(f"{CORRECTION_FILENAME} is no readable audio") from err
    if not taps.frames:
        raise ValueError(f"{CORRECTION_FILENAME} holds no taps")
    if (taps.samplerate, taps.channels) != (correction.sample_rate, correction.channels):
        raise ValueError(f"{CORRECTION_FILENAME} does not fit the format in {PROFILE_FILENAME}")
    if taps.frames > CORRECTION_MAX_S * taps.samplerate:
        raise ValueError(f"{CORRECTION_FILENAME} is longer than {CORRECTION_MAX_S:.0f} s")
    try:
        # a file whose header reads can still break off in its audio
        samples, _ = soundfile.read(taps_path, dtype="float32")
    except soundfile.LibsndfileError as err:
        raise ValueError(f"{CORRECTION_FILENAME} is no readable audio") from err
    if not np.isfinite(samples).all():
        raise ValueError(f"{CORRECTION_FILENAME} holds taps that are no numbers")
    if not samples.any():
        raise ValueError(f"{CORRECTION_FILENAME} holds only silence")
    return profile


def _write_profile(
    profile_dir: str, profile: StoredProfile, correction: bytes, room: StoredRoom | None
) -> None:
    """Write a profile folder, profile.json last so a listed profile has the rest (blocking)."""
    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    correction_path = Path(profile_dir, _correction_filename(profile))
    Path(f"{correction_path}.tmp").write_bytes(correction)
    Path(f"{correction_path}.tmp").replace(correction_path)
    if room is not None:
        write_json(os.path.join(profile_dir, ROOM_FILENAME), room.to_dict())
    write_json(os.path.join(profile_dir, PROFILE_FILENAME), profile.to_dict())
    # the taps before these stay for a stream that is about to open them
    kept = {correction_path.name, _correction_filename(profile, before=1)}
    for taps in Path(profile_dir).glob("correction*.wav"):
        if taps.name not in kept:
            taps.unlink(missing_ok=True)


def _correction_filename(profile: StoredProfile, before: int = 0) -> str:
    """
    Return the name of the file that holds the taps of a profile.

    :param profile: The profile.
    :param before: How many changes of the taps to go back.
    """
    revision = profile.correction.revision - before
    return CORRECTION_FILENAME if revision <= 0 else f"correction_{revision}.wav"
