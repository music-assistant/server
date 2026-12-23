"""Core controller that plays a stored room correction profile on each player."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import web
from music_assistant_models.auth import Scope
from music_assistant_models.enums import EventType
from music_assistant_models.errors import InvalidCommand, InvalidDataError
from music_assistant_models.room_correction import RoomCorrectionProfile, RoomCorrectionSetting

from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_authenticated_user,
    has_player_access,
    has_scope,
)
from music_assistant.helpers.api import api_command
from music_assistant.helpers.dsp import RoomCorrectionStage
from music_assistant.models.core_controller import CoreController

from .constants import (
    CORRECTION_FILENAME,
    EQUALIZER_APO_FILENAME,
    PROFILES_DIRNAME,
    PROFILES_ROUTE_PREFIX,
    ROOM_CORRECTION_DIRNAME,
    SHUTDOWN_FILES_TIMEOUT,
    TRANSLATION_OWNER,
    ErrorCode,
    api_error,
)
from .profiles import ProfileStore, equalizer_apo

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import CoreConfig

    from music_assistant.mass import MusicAssistant

    from .models import StoredProfile

UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9_.-]+")


class RoomCorrectionController(CoreController):
    """Keeps the room correction profiles and the profile each player plays."""

    domain: str = "room_correction"

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize the controller."""
        super().__init__(mass)
        self.manifest.name = "Room correction"
        self.manifest.description = "Corrects how a player sounds in its room."
        self.manifest.icon = "tune-vertical"
        self._unregister: list[Callable[[], None]] = []
        self._file_tasks: set[asyncio.Task[None]] = set()
        self.profiles = ProfileStore(
            os.path.join(mass.storage_path, ROOM_CORRECTION_DIRNAME, PROFILES_DIRNAME)
        )

    async def setup(self, config: CoreConfig) -> None:
        """Load the stored profiles and register the profile download route."""
        try:
            skipped = await self.profiles.load()
        except OSError as err:
            self.logger.warning("Could not read the room correction profiles: %s", err)
        else:
            for entry, reason in skipped.items():
                self.logger.warning(
                    "Skipping %s in the room correction profiles: %s", entry, reason
                )
        self._unregister = [
            self.mass.webserver.register_dynamic_route(
                f"{PROFILES_ROUTE_PREFIX}/*", self._serve_profile_file, "GET"
            ),
        ]

    async def close(self) -> None:
        """Unregister the download route and give pending profile file changes time to end."""
        for unregister in self._unregister:
            unregister()
        self._unregister = []
        if self._file_tasks:
            _, pending = await asyncio.wait(self._file_tasks, timeout=SHUTDOWN_FILES_TIMEOUT)
            if pending:
                self.logger.warning(
                    "Stopping before %d room correction profile file changes finished",
                    len(pending),
                )

    @api_command("room_correction/profiles/list", required_scope=Scope.CONFIG_PLAYERS_READ)
    def list_profiles(self, player_id: str) -> list[RoomCorrectionProfile]:
        """Return the room correction profiles of a player, newest first."""
        self._check_player_access(player_id)
        return [
            self._listed(profile)
            for profile in self.profiles.player_profiles(self._owner_id(player_id))
        ]

    @api_command("room_correction/profiles/rename", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def rename_profile(self, profile_id: str, name: str) -> RoomCorrectionProfile:
        """
        Rename a profile, adding the date when its player has another profile of that name.

        :param profile_id: The profile to rename.
        :param name: The new name.
        """
        self._get_profile(profile_id)
        if not (name := name.strip()):
            raise InvalidDataError(
                "A room correction profile needs a name.",
                translation_key="profile_name_missing",
                translation_owner=TRANSLATION_OWNER,
            )
        try:
            renamed = await self.profiles.rename(profile_id, name)
        except KeyError as err:
            raise api_error(InvalidCommand, ErrorCode.UNKNOWN_PROFILE) from err
        player_id = renamed.player_id
        if self.get_room_correction(player_id).profile_id == profile_id:
            # the playback details of the streams that play the profile name it
            self.mass.streams.audio_processing.update_player_room_correction_name(
                player_id, renamed.name
            )
        self._signal_profiles(player_id)
        return self._listed(renamed)

    @api_command("room_correction/profiles/delete", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def delete_profile(self, profile_id: str) -> None:
        """Delete a profile, switching its player's room correction off when it plays it."""
        player_id = self._get_profile(profile_id).player_id
        setting = self.get_room_correction(player_id)
        # forgotten before anything is awaited, so no command chooses it again meanwhile
        self.profiles.forget([profile_id])
        try:
            if setting.profile_id == profile_id:
                self._store_setting(player_id, False, None)
                await self.mass.config.follow_dsp_change(player_id, plays_changed=setting.enabled)
        finally:
            # also when playback failed to follow, else the profile is back after a restart
            await self._delete_profile_files([profile_id])
            self._signal_profiles(player_id)

    @api_command("room_correction/get", required_scope=Scope.CONFIG_PLAYERS_READ)
    def get_room_correction(self, player_id: str) -> RoomCorrectionSetting:
        """Return whether a player's room correction plays and the profile it plays."""
        self._check_player_access(player_id)
        return self._setting(self._owner_id(player_id))

    @api_command("room_correction/set", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def set_room_correction(
        self, player_id: str, enabled: bool, profile_id: str | None = None
    ) -> RoomCorrectionSetting:
        """
        Switch a player's room correction on or off and choose the profile it plays.

        Room correction plays whether the player's DSP is on or off.

        :param player_id: The player to change.
        :param enabled: Play the room correction.
        :param profile_id: One of the player's profiles, by default the one it has.
        """
        self._check_player_access(player_id)
        owner_id = self._owner_id(player_id)
        chosen = profile_id or self.get_room_correction(owner_id).profile_id
        profile = self.profiles.get(chosen)
        if (profile_id or enabled) and (profile is None or profile.player_id != owner_id):
            raise api_error(InvalidCommand, ErrorCode.UNKNOWN_PROFILE)
        return await self._apply_setting(owner_id, enabled, chosen)

    def selected_profile(self, player_id: str) -> StoredProfile | None:
        """Return the profile chosen for the room correction of a player, also while it is off."""
        return self.profiles.get(self._setting(self._owner_id(player_id)).profile_id)

    def playing_profile(self, player_id: str) -> StoredProfile | None:
        """Return the profile the room correction of a player plays, None when it plays none."""
        if not self._setting(self._owner_id(player_id)).enabled:
            return None
        return self.selected_profile(player_id)

    def correction_stage(self, profile: StoredProfile) -> RoomCorrectionStage:
        """Return the DSP stage that plays a stored profile."""
        correction = profile.correction
        return RoomCorrectionStage(
            ir_path=self.profiles.correction_path(profile.profile_id),
            sample_rate=correction.sample_rate,
            channels=correction.channels,
            delay=correction.delay_samples,
            gain_db=profile.level_match_db,
        )

    def remove_player_profiles(self, player_id: str) -> None:
        """Delete every profile and the room correction setting of a removed player."""
        self.mass.config.remove(f"{ROOM_CORRECTION_DIRNAME}/{player_id}")
        removed = self.profiles.forget(
            [profile.profile_id for profile in self.profiles.player_profiles(player_id)]
        )
        if not removed:
            return
        self._run_file_task(self._delete_profile_files([profile.profile_id for profile in removed]))
        self._signal_profiles(player_id)

    def move_player_profiles(self, player_id: str, new_player_id: str) -> None:
        """
        Hand every profile of a player to the player it is merged into.

        Its setting follows when the other player has chosen no profile, and then plays there.

        :param player_id: The player that goes.
        :param new_player_id: The player that stays.
        """
        setting = self._setting(player_id)
        self.mass.config.remove(f"{ROOM_CORRECTION_DIRNAME}/{player_id}")
        if not (moved := self.profiles.move(player_id, new_player_id)):
            return
        for profile in moved:
            self._run_file_task(self.profiles.write(profile.profile_id))
        self._signal_profiles(player_id)
        self._signal_profiles(new_player_id)
        if setting.profile_id is None or self._setting(new_player_id).profile_id is not None:
            return
        self._store_setting(new_player_id, setting.enabled, setting.profile_id)
        if setting.enabled:
            self.mass.create_task(self.mass.config.follow_dsp_change(new_player_id))

    def _run_file_task(self, coro: Coroutine[Any, Any, None]) -> None:
        """Change profile files in the background, finished before the server stops."""
        task = self.mass.create_task(coro)
        self._file_tasks.add(task)
        task.add_done_callback(self._file_tasks.discard)

    async def _delete_profile_files(self, profile_ids: list[str]) -> None:
        """Delete the folders of profiles, logging each one that stays and so comes back."""
        for profile_id, reason in (await self.profiles.delete_files(profile_ids)).items():
            self.logger.error(
                "Could not delete the files of room correction profile %s, "
                "it may be back after a restart: %s",
                profile_id,
                reason,
            )

    def _signal_profiles(self, player_id: str) -> None:
        """Send the profiles of a player to event subscribers."""
        self.mass.signal_event(
            EventType.ROOM_CORRECTION_PROFILES_UPDATED,
            object_id=player_id,
            data=[self._listed(profile) for profile in self.profiles.player_profiles(player_id)],
        )

    async def _apply_setting(
        self, player_id: str, enabled: bool, profile_id: str | None
    ) -> RoomCorrectionSetting:
        """Store a player's room correction setting and play it as a DSP save plays."""
        before = self.playing_profile(player_id)
        setting = self._store_setting(player_id, enabled, profile_id)
        await self.mass.config.follow_dsp_change(
            player_id, plays_changed=self.playing_profile(player_id) is not before
        )
        return setting

    def _store_setting(
        self, player_id: str, enabled: bool, profile_id: str | None
    ) -> RoomCorrectionSetting:
        """Store a player's room correction setting and tell the clients."""
        self.mass.config.set(
            self._setting_key(player_id), {"enabled": enabled, "profile_id": profile_id}
        )
        setting = self._setting(player_id)
        self.mass.signal_event(
            EventType.ROOM_CORRECTION_SETTING_UPDATED, object_id=player_id, data=setting
        )
        return setting

    def _setting(self, owner_id: str) -> RoomCorrectionSetting:
        """Return the stored setting of a player, off when its profile is not stored."""
        stored = self.mass.config.get(self._setting_key(owner_id))
        profile_id = stored.get("profile_id") if isinstance(stored, dict) else None
        if not isinstance(profile_id, str) or self.profiles.get(profile_id) is None:
            return RoomCorrectionSetting(player_id=owner_id)
        return RoomCorrectionSetting(
            player_id=owner_id, enabled=stored.get("enabled") is True, profile_id=profile_id
        )

    def _get_profile(self, profile_id: str) -> StoredProfile:
        """Return a stored profile, raising when it is unknown or its player is not the user's."""
        if (profile := self.profiles.get(profile_id)) is None:
            raise api_error(InvalidCommand, ErrorCode.UNKNOWN_PROFILE)
        self._check_player_access(profile.player_id)
        return profile

    def _owner_id(self, player_id: str) -> str:
        """Return the player whose DSP config holds the room correction of a player."""
        return self.mass.config.get_player_dsp_config_id(player_id)

    def _check_player_access(self, player_id: str) -> None:
        """
        Check that the current user may use a player and the player that holds its correction.

        :param player_id: The player a command is about.
        :raises InsufficientPermissions: if the current user may not use either player.
        """
        self.mass.players.check_player_access(player_id)
        if (owner_id := self._owner_id(player_id)) != player_id:
            self.mass.players.check_player_access(owner_id)

    def _listed(self, profile: StoredProfile) -> RoomCorrectionProfile:
        """Return a profile as the API lists it, with whether its bands can be downloaded."""
        return RoomCorrectionProfile(
            profile_id=profile.profile_id,
            name=profile.name,
            created_at=profile.created_at,
            session_id=profile.session_id,
            variant=profile.variant,
            sound=profile.sound,
            options=profile.options,
            equalizer_apo=equalizer_apo(profile) is not None,
        )

    async def _serve_profile_file(self, request: web.Request) -> web.Response:
        """Serve the taps of a profile as WAV, or its bands as an Equalizer APO configuration."""
        if (refusal := await _refuse_download(request)) is not None:
            return refusal
        profile_id, _, name = request.path.removeprefix(f"{PROFILES_ROUTE_PREFIX}/").partition("/")
        if (profile := self.profiles.get(profile_id)) is None:
            raise web.HTTPNotFound
        if not self._may_use_player(await get_authenticated_user(request), profile.player_id):
            return web.Response(status=403, text="Not allowed to use this player")
        filename = UNSAFE_FILENAME_CHARS.sub("_", profile.name)
        if name == CORRECTION_FILENAME:
            path = self.profiles.correction_path(profile_id)
            return web.Response(
                body=await asyncio.to_thread(Path(path).read_bytes),
                content_type="audio/wav",
                headers={"Content-Disposition": f'attachment; filename="{filename}.wav"'},
            )
        if name == EQUALIZER_APO_FILENAME and (text := equalizer_apo(profile)) is not None:
            return web.Response(
                text=text,
                headers={"Content-Disposition": f'attachment; filename="{filename}.txt"'},
            )
        raise web.HTTPNotFound

    def _may_use_player(self, user: User | None, player_id: str) -> bool:
        """Return whether a user may use a player and the player that holds its correction."""
        return all(
            has_player_access(user, checked_id, self.mass.players.get_player(checked_id))
            for checked_id in {player_id, self._owner_id(player_id)}
        )

    @staticmethod
    def _setting_key(player_id: str) -> str:
        """Return the config key of a player's room correction setting."""
        return f"{ROOM_CORRECTION_DIRNAME}/{player_id}/setting"


async def _refuse_download(request: web.Request) -> web.Response | None:
    """Return the response that refuses a download to a user who may not read player settings."""
    if (user := await get_authenticated_user(request)) is None:
        return web.Response(
            status=401,
            text="Authentication required",
            headers={"WWW-Authenticate": 'Bearer realm="Music Assistant"'},
        )
    if not has_scope(user, Scope.CONFIG_PLAYERS_READ):
        return web.Response(status=403, text="Not allowed to read player settings")
    return None
