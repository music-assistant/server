"""DSP configuration handling for the ConfigController."""

from __future__ import annotations

import asyncio
import base64
import binascii
import os
from contextlib import suppress
from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final

import aiofiles
import shortuuid
from music_assistant_models.auth import Scope
from music_assistant_models.dsp import (
    ConvolutionFilter,
    DSPConfig,
    DSPConfigPreset,
    GainFilter,
    LoudnessFilter,
    SafetyLimiterFilter,
)
from music_assistant_models.enums import EventType
from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import (
    CONF_PLAYER_DSP,
    CONF_PLAYER_DSP_IRS,
    CONF_PLAYER_DSP_PRESETS,
    DSP_IR_ID_RE,
    DSP_IRS_DIRNAME,
)
from music_assistant.helpers.api import api_command
from music_assistant.helpers.dsp import get_dsp_filter
from music_assistant.helpers.dsp_loudness import initial_reference_volume, is_loudness_on
from music_assistant.helpers.process import check_output
from music_assistant.helpers.security import is_safe_path
from music_assistant.helpers.tags import async_parse_tags

if TYPE_CHECKING:
    from music_assistant import MusicAssistant
# cap the accepted upload so a caller cannot exhaust memory or disk; IRs are small
MAX_IR_BYTES: Final = 10 * 1024 * 1024
# afir rejects anything over 30 seconds at playback time, so cap it at upload
MAX_IR_SECONDS: Final = 10.0
# bound the transcode so a crafted upload cannot leave ffmpeg running forever
IR_TRANSCODE_TIMEOUT: Final = 60.0
# a mono IR is applied to both channels and a stereo one channel per side, but afir
# would silently downmix anything wider (e.g. a four channel true stereo IR) to match
# the stream, blending the measurements instead of applying them
MAX_IR_CHANNELS: Final = 2
# how long after a save the clients are told at the latest that its DSP config is heard
DSP_APPLIED_TIMEOUT_SECONDS: Final = 15.0


class DSPConfigMixin:
    """Mixin providing DSP configuration handling for the ConfigController."""

    # Type hints for attributes/methods provided by the class this mixin is used with
    if TYPE_CHECKING:
        mass: MusicAssistant
        _dsp_applied_owed: dict[str, DSPConfig]

        def get(self, key: str, default: Any = None) -> Any: ...  # noqa: D102

        def set(self, key: str, value: Any) -> None: ...  # noqa: D102

        def remove(self, key: str) -> None: ...  # noqa: D102

    @api_command("config/players/dsp/get", required_scope=Scope.CONFIG_PLAYERS_READ)
    def get_player_dsp_config(self, player_id: str) -> DSPConfig:
        """
        Return the DSP Configuration for a player.

        In case the player does not have a DSP configuration, a default one is returned.
        """
        if raw_conf := self.get(f"{CONF_PLAYER_DSP}/{player_id}"):
            return DSPConfig.from_dict(raw_conf)
        # return default DSP config
        dsp_config = DSPConfig(
            filters=[GainFilter(enabled=True), SafetyLimiterFilter(enabled=True)]
        )
        # The DSP config does not do anything by default, so we disable it
        dsp_config.enabled = False
        return dsp_config

    @api_command("config/players/dsp/all", required_scope=Scope.CONFIG_PLAYERS_READ)
    def get_player_dsp_configs(self) -> dict[str, DSPConfig]:
        """Return the DSP Configuration of every player the user can see, by player id."""
        return {
            player.player_id: self.get_player_dsp_config(player.player_id)
            for player in self.mass.players.all_players()
        }

    def get_player_dsp_config_id(self, player_id: str) -> str:
        """Return the player whose DSP config a player streams with."""
        player = self.mass.players.get_player(player_id)
        if player is None or (protocol := player.resolve_output_protocol()) is None:
            return player_id
        # a group protocol hands its stream to the protocol of its leader, as the stream path does
        return self.mass.streams.audio.resolve_player_dsp_config_id(
            protocol.resolve_output_protocol()
        )

    @api_command("config/players/dsp/save", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def save_dsp_config(self, player_id: str, config: DSPConfig) -> DSPConfig:
        """
        Save/update DSPConfig for a player.

        This method will validate the config and apply it to the player.
        """
        config = deepcopy(config)
        self._prepare_loudness(player_id, config)
        # switching DSP on/off keeps the preset selection, any other change clears it
        preset = self._get_dsp_preset(config.preset_id)
        if preset is None or not _dsp_settings_equal(
            self._preset_config(player_id, preset, config), config
        ):
            config.preset_id = None
        return await self._save_dsp_config(player_id, config)

    @api_command("config/players/dsp/apply_preset", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def apply_dsp_preset(self, player_id: str, preset_id: str) -> DSPConfig:
        """
        Apply a persisted DSP preset to a player.

        Loudness without a reference volume plays the player's own. The player's room correction
        stays as it is.

        :param player_id: Player that should use the preset.
        :param preset_id: Preset identifier to apply.
        """
        if (preset := self._get_dsp_preset(preset_id)) is None:
            msg = f"DSP preset {preset_id} not found"
            raise KeyError(msg)
        config = self._preset_config(player_id, preset, self.get_player_dsp_config(player_id))
        return await self._save_dsp_config(player_id, config)

    async def follow_dsp_change(self, player_id: str, *, plays_changed: bool = True) -> None:
        """
        Let playback follow a change of what a player's DSP plays outside its stored config.

        The clients are told as after a save, and the streams of the player that start from now
        on follow later changes for a while.

        :param player_id: The player whose DSP config the change belongs to.
        :param plays_changed: False when the change leaves what the player plays as it is, the
            clients are then told at once that it is heard, unless they still wait to be told
            of an earlier change, which then answers this one too.
        """
        config = self.get_player_dsp_config(player_id)
        owed = player_id in self._dsp_applied_owed
        if plays_changed or not owed:
            self._publish_dsp_config(player_id, config)
        self.mass.streams.audio.mark_dsp_live(self.get_player_dsp_config_id(player_id))
        if plays_changed:
            await self._apply_dsp_config(player_id, config)
        elif not owed:
            self._signal_dsp_applied(player_id, config)

    def remove_player_dsp_config(self, player_id: str) -> None:
        """Remove the stored DSP config of a player, and what the clients are owed for it."""
        self.remove(f"{CONF_PLAYER_DSP}/{player_id}")
        self._dsp_applied_owed.pop(player_id, None)
        self.mass.cancel_timer(f"dsp_applied_{player_id}")

    @api_command("config/dsp_presets/get", required_scope=Scope.CONFIG_PLAYERS_READ)
    async def get_dsp_presets(self) -> list[DSPConfigPreset]:
        """Return all user-defined DSP presets."""
        raw_presets = self.get(CONF_PLAYER_DSP_PRESETS, {})
        return [DSPConfigPreset.from_dict(preset) for preset in raw_presets.values()]

    @api_command("config/dsp_presets/save", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def save_dsp_presets(self, preset: DSPConfigPreset) -> DSPConfigPreset:
        """
        Save/update a user-defined DSP presets.

        This method will validate the config before saving it to the persistent storage.
        """
        preset = deepcopy(preset)
        preset.config.preset_id = None
        preset.validate()
        self._validate_dsp_ir_refs(preset.config)

        previous = self._get_dsp_preset(preset.preset_id) if preset.preset_id else None
        if preset.preset_id is None:
            # Generate a new preset_id if it does not exist
            preset.preset_id = shortuuid.random(8).lower()

        # Save the preset to the persistent storage
        self.set(f"{CONF_PLAYER_DSP_PRESETS}/preset_{preset.preset_id}", preset.to_dict())
        if previous:
            if not _dsp_settings_equal(previous.config, preset.config):
                self._clear_dsp_preset_assignments(preset.preset_id)

        all_presets = await self.get_dsp_presets()

        self.mass.signal_event(
            EventType.DSP_PRESETS_UPDATED,
            data=all_presets,
        )

        return preset

    @api_command("config/dsp_presets/remove", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def remove_dsp_preset(self, preset_id: str) -> None:
        """Remove a user-defined DSP preset."""
        self.remove(f"{CONF_PLAYER_DSP_PRESETS}/preset_{preset_id}")
        self._clear_dsp_preset_assignments(preset_id)

        all_presets = await self.get_dsp_presets()

        self.mass.signal_event(
            EventType.DSP_PRESETS_UPDATED,
            data=all_presets,
        )

    @api_command("config/dsp_irs/list", required_scope=Scope.CONFIG_PLAYERS_READ)
    def get_dsp_irs(self) -> list[dict[str, Any]]:
        """Return the metadata for all stored convolution impulse responses."""
        stored: dict[str, dict[str, Any]] = self.get(CONF_PLAYER_DSP_IRS, {})
        return list(stored.values())

    @api_command("config/dsp_irs/upload", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def upload_dsp_ir(self, name: str, data: str) -> dict[str, Any]:
        """
        Store a convolution impulse response and return its metadata record.

        :param name: Display name for the impulse response.
        :param data: Base64 encoded contents of the audio file to store.
        """
        # base64 inflates by roughly 4/3, so bound the encoded input before decoding
        # to cap memory, then confirm the decoded size against the real limit
        if len(data) > MAX_IR_BYTES // 3 * 4 + 8:
            raise InvalidDataError("Impulse response file exceeds the size limit")
        try:
            raw = base64.b64decode(data, validate=True)
        except binascii.Error as err:
            raise InvalidDataError("Impulse response data is not valid base64") from err
        return await self.store_dsp_ir(name, raw)

    async def store_dsp_ir(self, name: str, raw: bytes) -> dict[str, Any]:
        """
        Store a convolution impulse response and return its metadata record.

        :param name: Display name for the impulse response.
        :param raw: Contents of the audio file to store.
        """
        if len(raw) > MAX_IR_BYTES:
            raise InvalidDataError("Impulse response file exceeds the size limit")

        ir_dir = self._dsp_irs_dir()
        await asyncio.to_thread(os.makedirs, ir_dir, exist_ok=True)
        ir_id = shortuuid.random(8).lower()
        upload_path = os.path.join(ir_dir, f".{ir_id}.upload")
        ir_path = self._dsp_ir_path(ir_id)

        async with aiofiles.open(upload_path, "wb") as ir_file:
            await ir_file.write(raw)
        try:
            # transcoding to wav both validates the upload is decodable audio and
            # gives afir a format it can always read back at playback time
            returncode, output = await check_output(
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                # restrict to the file protocol so a crafted upload (e.g. a playlist
                # or concat script) cannot make ffmpeg reach out over the network
                "-protocol_whitelist",
                "file",
                "-i",
                upload_path,
                # bound the decoded output so a small but very long input cannot fill
                # the disk before the duration check below runs. the extra second keeps
                # an over-long response above the cap, so that check still rejects it
                "-t",
                str(MAX_IR_SECONDS + 1),
                "-c:a",
                "pcm_f32le",
                ir_path,
                timeout=IR_TRANSCODE_TIMEOUT,
            )
            if returncode != 0:
                msg = output.decode(errors="replace").strip()
                raise InvalidDataError(f"Uploaded file is not valid audio: {msg}")  # noqa: TRY301 - cleanup in except below
            tags = await async_parse_tags(ir_path)
            if tags.channels > MAX_IR_CHANNELS:
                raise InvalidDataError(  # noqa: TRY301 - cleanup in except below
                    f"Impulse response has {tags.channels} channels: "
                    "only mono and stereo files are supported"
                )
            if tags.duration is not None and tags.duration > MAX_IR_SECONDS:
                raise InvalidDataError(  # noqa: TRY301 - cleanup in except below
                    f"Impulse response is {tags.duration:.1f} seconds long: "
                    f"the limit is {MAX_IR_SECONDS:.0f} seconds"
                )
        except TimeoutError:
            await self._remove_file(ir_path)
            raise InvalidDataError("Impulse response took too long to convert") from None
        except BaseException:
            # drop the IR if any upload error happened
            await self._remove_file(ir_path)
            raise
        finally:
            await self._remove_file(upload_path)

        record = {
            "ir_id": ir_id,
            "name": name,
            "sample_rate": tags.sample_rate,
            "channels": tags.channels,
            "duration": tags.duration,
        }
        stored: dict[str, dict[str, Any]] = self.get(CONF_PLAYER_DSP_IRS, {})
        stored[ir_id] = record
        self.set(CONF_PLAYER_DSP_IRS, stored)

        self.mass.signal_event(
            EventType.DSP_IRS_UPDATED,
            data=self.get_dsp_irs(),
        )

        return record

    @api_command("config/dsp_irs/remove", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def remove_dsp_ir(self, ir_id: str) -> None:
        """Remove a stored convolution impulse response by its identifier."""
        stored: dict[str, dict[str, Any]] = self.get(CONF_PLAYER_DSP_IRS, {})
        known = stored.pop(ir_id, None) is not None
        if known:
            self.set(CONF_PLAYER_DSP_IRS, stored)
        removed_file = False
        try:
            ir_path = self._dsp_ir_path(ir_id)
        except InvalidDataError:
            # an unusable stored id has no file to remove, but the record is gone
            if not known:
                raise
        else:
            removed_file = await self._remove_file(ir_path)
        cleared = await self._clear_dsp_ir_assignments(ir_id)
        if not (known or removed_file or cleared):
            return

        self.mass.signal_event(
            EventType.DSP_IRS_UPDATED,
            data=self.get_dsp_irs(),
        )

    def _get_dsp_preset(self, preset_id: str | None) -> DSPConfigPreset | None:
        """Return a DSP preset by identifier."""
        if preset_id is None:
            return None
        if raw_preset := self.get(f"{CONF_PLAYER_DSP_PRESETS}/preset_{preset_id}"):
            return DSPConfigPreset.from_dict(raw_preset)
        return None

    def _preset_config(
        self, player_id: str, preset: DSPConfigPreset, stored: DSPConfig
    ) -> DSPConfig:
        """
        Return the DSP config a player plays a preset with.

        :param player_id: The player that plays it.
        :param preset: The preset to play.
        :param stored: The player's DSP config, which supplies what the preset leaves to it.
        """
        config = deepcopy(preset.config)
        config.preset_id = preset.preset_id
        config.enabled = True
        loudness = get_dsp_filter(config, LoudnessFilter)
        if loudness is not None and loudness.reference_volume is None:
            own_loudness = get_dsp_filter(stored, LoudnessFilter)
            loudness.reference_volume = own_loudness.reference_volume if own_loudness else None
        self._prepare_loudness(player_id, config)
        return config

    def _prepare_loudness(self, player_id: str, config: DSPConfig) -> None:
        """
        Prepare the loudness of a DSP config to be stored.

        Loudness that plays without a reference volume gets the one it starts from.

        :param player_id: The player whose DSP config it is.
        :param config: The DSP config, changed in place.
        """
        loudness = get_dsp_filter(config, LoudnessFilter)
        if loudness is None:
            return
        if loudness.reference_volume is not None or not is_loudness_on(config):
            return
        player = self.mass.players.get_player(player_id)
        loudness.reference_volume = initial_reference_volume(
            player.state.volume_level if player else None
        )

    async def _save_dsp_config(self, player_id: str, config: DSPConfig) -> DSPConfig:
        """Persist and apply a validated DSP configuration."""
        config.validate()
        self._validate_dsp_ir_refs(config)
        previous = self.get_player_dsp_config(player_id)
        self.set(f"{CONF_PLAYER_DSP}/{player_id}", config.to_dict())
        # published before the change is applied, which a newer save can overtake
        self._publish_dsp_config(player_id, config)
        # marked before the change is applied, so a stream it restarts follows later changes
        self.mass.streams.audio.mark_dsp_live(self.get_player_dsp_config_id(player_id))
        if previous.enabled or config.enabled:
            await self._apply_dsp_config(player_id, config)
            return config
        if previous.preset_id != config.preset_id:
            self.mass.streams.audio_processing.update_player_dsp_preset(
                player_id,
                config.preset_id,
            )
        self._signal_dsp_applied(player_id, config)
        return config

    def _publish_dsp_config(self, player_id: str, config: DSPConfig) -> None:
        """Tell the clients the stored DSP config of a player, which owes them when it is heard."""
        self.mass.signal_event(
            EventType.PLAYER_DSP_CONFIG_UPDATED,
            object_id=player_id,
            data=config,
        )
        self._dsp_applied_owed[player_id] = config

    async def _apply_dsp_config(self, player_id: str, config: DSPConfig) -> None:
        """
        Let playback follow the stored DSP config of a player and tell the clients when it is heard.

        :param player_id: The player whose DSP config was stored.
        :param config: The stored config, as it was published.
        """
        # the clients are told no later than this, however long playback takes to follow
        self.mass.call_later(
            DSP_APPLIED_TIMEOUT_SECONDS,
            self._signal_dsp_applied,
            player_id,
            config,
            task_id=f"dsp_applied_{player_id}",
        )
        try:
            heard = await self.mass.players.on_player_dsp_change(player_id)
        except BaseException:
            # the config is stored, also when playback failed to follow it
            self._signal_dsp_applied(player_id, config)
            raise
        heard.add_done_callback(
            lambda told: self._signal_dsp_applied(player_id, config, told.result())
        )

    def _signal_dsp_applied(
        self, player_id: str, config: DSPConfig, heard_at: float | None = None
    ) -> None:
        """
        Tell the clients when the stored DSP config of a player is heard, once per config.

        Nothing is told for a config that a newer one has replaced.

        :param player_id: The player whose DSP config was stored.
        :param config: The stored config, as it was published.
        :param heard_at: The event loop time the config is heard, None for now.
        """
        if self._dsp_applied_owed.get(player_id) is not config:
            return
        del self._dsp_applied_owed[player_id]
        self.mass.cancel_timer(f"dsp_applied_{player_id}")
        self.mass.signal_event(
            EventType.PLAYER_DSP_APPLIED,
            object_id=player_id,
            data=max(0.0, heard_at - self.mass.loop.time()) if heard_at is not None else 0.0,
        )

    def _clear_dsp_preset_assignments(self, preset_id: str) -> None:
        """Clear a preset selection without changing player DSP values."""
        raw_configs: dict[str, dict[str, Any]] = self.get(CONF_PLAYER_DSP, {})
        for player_id, raw_config in tuple(raw_configs.items()):
            config = DSPConfig.from_dict(raw_config)
            if config.preset_id != preset_id:
                continue
            config.preset_id = None
            self.set(f"{CONF_PLAYER_DSP}/{player_id}", config.to_dict())
            self.mass.streams.audio_processing.update_player_dsp_preset(player_id, None)
            self._publish_dsp_config(player_id, config)
            self._signal_dsp_applied(player_id, config)

    async def _clear_dsp_ir_assignments(self, ir_id: str) -> bool:
        """
        Blank a removed impulse response from any player config or preset using it.

        :param ir_id: The impulse response identifier to clear.
        :return: True if any config or preset was changed.
        """
        cleared = False
        raw_configs: dict[str, dict[str, Any]] = self.get(CONF_PLAYER_DSP, {})
        for player_id in tuple(raw_configs):
            # read when its turn comes, a save can come in while the change before is applied
            if not (raw_config := self.get(f"{CONF_PLAYER_DSP}/{player_id}")):
                continue
            config = DSPConfig.from_dict(raw_config)
            if not _blank_convolution_ir(config, ir_id):
                continue
            self.set(f"{CONF_PLAYER_DSP}/{player_id}", config.to_dict())
            cleared = True
            # published before the change is applied, which a newer save can overtake
            self._publish_dsp_config(player_id, config)
            if config.enabled:
                # dropping the convolution changes what the player should hear, so the
                # stream has to be rebuilt the same way a saved config change does it
                await self._apply_dsp_config(player_id, config)
            else:
                self._signal_dsp_applied(player_id, config)
        raw_presets: dict[str, dict[str, Any]] = self.get(CONF_PLAYER_DSP_PRESETS, {})
        presets_changed = False
        for preset_key, raw_preset in tuple(raw_presets.items()):
            preset = DSPConfigPreset.from_dict(raw_preset)
            if not _blank_convolution_ir(preset.config, ir_id):
                continue
            self.set(f"{CONF_PLAYER_DSP_PRESETS}/{preset_key}", preset.to_dict())
            cleared = True
            presets_changed = True

        if presets_changed:
            self.mass.signal_event(
                EventType.DSP_PRESETS_UPDATED,
                data=await self.get_dsp_presets(),
            )
        return cleared

    def _validate_dsp_ir_refs(self, config: DSPConfig) -> None:
        """
        Reject a config naming an impulse response this server does not hold.

        :param config: The DSP configuration to check.
        """
        stored: dict[str, dict[str, Any]] = self.get(CONF_PLAYER_DSP_IRS, {})
        for dsp_filter in config.filters:
            # an empty id is the "none selected yet" value, which stays allowed
            if not isinstance(dsp_filter, ConvolutionFilter):
                continue
            ir_ids = [dsp_filter.ir_id, *dsp_filter.per_channel_irs.values()]
            for ir_id in ir_ids:
                # an empty id is the "none selected yet" value, which stays allowed
                if ir_id and ir_id not in stored:
                    raise InvalidDataError(f"Unknown impulse response: {ir_id!r}")

    def _dsp_irs_dir(self) -> str:
        """Return the directory holding convolution impulse response files."""
        return os.path.join(self.mass.storage_path, DSP_IRS_DIRNAME)

    def _dsp_ir_path(self, ir_id: str) -> str:
        """
        Return the on-disk path for an impulse response, rejecting unsafe ids.

        :param ir_id: The impulse response identifier to resolve.
        """
        ir_dir = self._dsp_irs_dir()
        ir_path = os.path.join(ir_dir, f"{ir_id}.wav")
        if not DSP_IR_ID_RE.match(ir_id) or not is_safe_path(ir_path, ir_dir):
            raise InvalidDataError(f"Invalid impulse response id: {ir_id!r}")
        return ir_path

    async def _remove_file(self, path: str) -> bool:
        """Delete a file if it exists, reporting whether it was there."""
        with suppress(FileNotFoundError):
            await asyncio.to_thread(os.remove, path)
            return True
        return False


def _blank_convolution_ir(config: DSPConfig, ir_id: str) -> bool:
    """
    Blank any convolution filter in the config that references ir_id, in place.

    :param config: The DSP configuration to update.
    :param ir_id: The impulse response identifier to clear.
    :return: True if the config was changed.
    """
    cleared = False
    for dsp_filter in config.filters:
        if isinstance(dsp_filter, ConvolutionFilter):
            if dsp_filter.ir_id == ir_id:
                dsp_filter.ir_id = ""
                cleared = True
            for channel, assigned in list(dsp_filter.per_channel_irs.items()):
                if assigned == ir_id:
                    dsp_filter.per_channel_irs[channel] = ""
                    cleared = True
    return cleared


def _dsp_settings_equal(left: DSPConfig, right: DSPConfig) -> bool:
    """Return True when two DSP configs hold the same settings, ignoring on/off and preset."""
    left = replace(left, enabled=True, preset_id=None)
    right = replace(right, enabled=True, preset_id=None)
    return left == right
