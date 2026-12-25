"""Tests for DSP configuration and preset persistence."""

from __future__ import annotations

import asyncio
import base64
import re
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from music_assistant_models.dsp import (
    AudioChannel,
    ConvolutionFilter,
    DSPConfig,
    DSPConfigPreset,
    GainFilter,
    LoudnessFilter,
    SafetyLimiterFilter,
    ToneControlFilter,
)
from music_assistant_models.enums import EventType
from music_assistant_models.errors import InvalidDataError, PlayerCommandFailed

from music_assistant.controllers.config.dsp import (
    DSP_APPLIED_TIMEOUT_SECONDS,
    MAX_IR_BYTES,
    MAX_IR_SECONDS,
    DSPConfigMixin,
)
from music_assistant.helpers.json import json_dumps, json_loads

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


class _DSPConfigStore(DSPConfigMixin):
    """In-memory DSP configuration store for focused controller tests."""

    def __init__(self) -> None:
        """Initialize the store and controller dependencies."""
        self._data: dict[str, Any] = {}
        self._dsp_applied_owed: dict[str, DSPConfig] = {}
        self.update_player_dsp_preset = MagicMock()
        self.signal_event = MagicMock()
        self.on_player_dsp_change = AsyncMock(side_effect=lambda _player_id: self.heard_in(0.0))
        self.mark_dsp_live = MagicMock()
        # the timers the store was asked for and has not cancelled, by their id
        self.timers: dict[str, Any] = {}
        # the event loop time the store tells
        self.now = 1000.0
        self.known_players: dict[str, Any] = {}
        self.mass = cast(
            "MusicAssistant",
            SimpleNamespace(
                players=SimpleNamespace(
                    on_player_dsp_change=self.on_player_dsp_change,
                    get_player=self.known_players.get,
                ),
                streams=SimpleNamespace(
                    audio=SimpleNamespace(
                        resolve_player_dsp_config_id=lambda protocol: protocol.dsp_config_id,
                        mark_dsp_live=self.mark_dsp_live,
                    ),
                    audio_processing=SimpleNamespace(
                        update_player_dsp_preset=self.update_player_dsp_preset
                    ),
                ),
                signal_event=self.signal_event,
                call_later=self._call_later,
                cancel_timer=lambda task_id: self.timers.pop(task_id, None),
                loop=SimpleNamespace(time=lambda: self.now),
            ),
        )

    def heard_in(self, seconds: float) -> asyncio.Future[float]:
        """Return what playback answers to a DSP change that is heard after some seconds."""
        heard: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        heard.set_result(self.now + seconds)
        return heard

    def fire_timers(self) -> None:
        """Run the timers that are due once their time has passed."""
        for task_id, timer in list(self.timers.items()):
            del self.timers[task_id]
            _delay, target, *args = timer.args
            target(*args)

    def applied_events(self) -> list[tuple[str, float]]:
        """Return the player and the seconds until it is heard of each applied event so far."""
        return [
            (call.kwargs["object_id"], call.kwargs["data"])
            for call in self.signal_event.call_args_list
            if call.args == (EventType.PLAYER_DSP_APPLIED,)
        ]

    def _call_later(self, *args: Any, task_id: str) -> None:
        """Keep a timer, in place of the one with the same id."""
        self.timers[task_id] = call(*args)

    def get(self, key: str, default: Any = None) -> Any:
        """Return a value from the nested test store."""
        value: Any = self._data
        for subkey in key.split("/"):
            if not isinstance(value, dict) or subkey not in value:
                return default
            value = value[subkey]
        return value

    def set(self, key: str, value: Any) -> None:
        """Set a value in the nested test store."""
        parent = self._data
        subkeys = key.split("/")
        for subkey in subkeys[:-1]:
            parent = parent.setdefault(subkey, {})
        parent[subkeys[-1]] = value

    def remove(self, key: str) -> None:
        """Remove a value from the nested test store."""
        parent = self._data
        subkeys = key.split("/")
        for subkey in subkeys[:-1]:
            if subkey not in parent:
                return
            parent = parent[subkey]
        parent.pop(subkeys[-1], None)


async def test_apply_preset_and_manual_save_reset_identity() -> None:
    """Preset application persists identity and a manual save clears it."""
    config = _DSPConfigStore()
    preset = await config.save_dsp_presets(
        DSPConfigPreset(
            name="Warm",
            preset_id="warm",
            config=DSPConfig(
                enabled=True,
                filters=[ToneControlFilter(enabled=True, bass_level=2.0)],
                preset_id="other",
            ),
        )
    )

    applied = await config.apply_dsp_preset("player-1", "warm")

    assert preset.config.preset_id is None
    assert applied.preset_id == "warm"
    assert config.get_player_dsp_config("player-1") == applied
    applied.input_gain = -1.5
    saved = await config.save_dsp_config("player-1", applied)
    assert saved.preset_id is None
    assert config.get_player_dsp_config("player-1").preset_id is None


async def test_get_player_dsp_configs_of_visible_players() -> None:
    """All visible players are returned with their saved or default DSP config."""
    config = _DSPConfigStore()
    await config.save_dsp_presets(
        DSPConfigPreset(name="Warm", preset_id="warm", config=DSPConfig())
    )
    applied = await config.apply_dsp_preset("player_1", "warm")
    await config.apply_dsp_preset("hidden_player", "warm")
    visible_players = [
        SimpleNamespace(player_id="player_1"),
        SimpleNamespace(player_id="player_2"),
    ]
    with patch.object(
        config.mass.players, "all_players", return_value=visible_players, create=True
    ):
        configs = config.get_player_dsp_configs()

    assert configs == {
        "player_1": applied,
        "player_2": config.get_player_dsp_config("player_2"),
    }
    assert json_loads(json_dumps(configs))["player_1"]["preset_id"] == "warm"


async def test_toggling_enabled_keeps_preset_identity() -> None:
    """Switching DSP off and on again keeps the applied preset selected."""
    config = _DSPConfigStore()
    await config.save_dsp_presets(
        DSPConfigPreset(
            name="Warm",
            preset_id="warm",
            config=DSPConfig(enabled=True, filters=[ToneControlFilter(enabled=True)]),
        )
    )
    applied = await config.apply_dsp_preset("player-1", "warm")

    applied.enabled = False
    disabled = await config.save_dsp_config("player-1", applied)
    assert disabled.enabled is False
    assert disabled.preset_id == "warm"

    disabled.enabled = True
    enabled = await config.save_dsp_config("player-1", disabled)
    assert enabled.preset_id == "warm"
    assert config.get_player_dsp_config("player-1").preset_id == "warm"


async def test_manual_save_cannot_claim_unmatched_preset() -> None:
    """A saved config only keeps a preset identity when its settings match that preset."""
    config = _DSPConfigStore()
    await config.save_dsp_presets(
        DSPConfigPreset(name="Quiet", preset_id="quiet", config=DSPConfig(input_gain=-2.0))
    )

    saved = await config.save_dsp_config(
        "player-1", DSPConfig(enabled=True, input_gain=-4.0, preset_id="quiet")
    )
    assert saved.preset_id is None
    saved = await config.save_dsp_config("player-1", DSPConfig(enabled=True, preset_id="missing"))
    assert saved.preset_id is None


async def test_apply_preset_enables_dsp() -> None:
    """Applying a preset turns DSP on, even when the preset was saved while DSP was off."""
    config = _DSPConfigStore()
    await config.save_dsp_presets(
        DSPConfigPreset(name="Quiet", preset_id="quiet", config=DSPConfig(enabled=False))
    )

    applied = await config.apply_dsp_preset("player-1", "quiet")

    assert applied.enabled is True
    assert config.get_player_dsp_config("player-1").enabled is True


def _player_at(volume: int) -> SimpleNamespace:
    """Return a player at a volume that renders with its own DSP config."""
    return SimpleNamespace(
        state=SimpleNamespace(volume_level=volume), resolve_output_protocol=lambda: None
    )


async def test_loudness_switched_on_without_a_reference_stores_the_one_it_starts_from() -> None:
    """The reference loudness starts from is stored, so it stays when the volume moves."""
    config = _DSPConfigStore()
    config.known_players["player-1"] = _player_at(33)

    saved = await config.save_dsp_config(
        "player-1", DSPConfig(enabled=True, filters=[LoudnessFilter(enabled=True)])
    )

    assert saved.filters == [LoudnessFilter(enabled=True, reference_volume=33)]
    assert config.get_player_dsp_config("player-1") == saved


async def test_loudness_takes_its_reference_at_the_save_after_which_it_plays() -> None:
    """Loudness saved while the DSP is off starts from the volume at which the DSP goes on."""
    config = _DSPConfigStore()
    config.known_players["player-1"] = _player_at(33)
    saved_off = await config.save_dsp_config(
        "player-1", DSPConfig(enabled=False, filters=[LoudnessFilter(enabled=True)])
    )
    config.known_players["player-1"] = _player_at(60)

    saved_on = await config.save_dsp_config("player-1", replace(saved_off, enabled=True))

    assert saved_off.filters == [LoudnessFilter(enabled=True)]
    assert saved_on.filters == [LoudnessFilter(enabled=True, reference_volume=60)]


async def test_preset_keeps_loudness_with_its_reference_volume() -> None:
    """A preset plays loudness with the reference volume it was saved with."""
    config = _DSPConfigStore()
    await config.save_dsp_config(
        "player-1",
        DSPConfig(enabled=True, filters=[LoudnessFilter(enabled=True, reference_volume=40)]),
    )
    preset = await config.save_dsp_presets(
        DSPConfigPreset(
            name="Late",
            config=DSPConfig(filters=[LoudnessFilter(enabled=True, reference_volume=55)]),
        )
    )

    applied = await config.apply_dsp_preset("player-1", str(preset.preset_id))

    assert applied.filters == [LoudnessFilter(enabled=True, reference_volume=55)]


@pytest.mark.parametrize(("stored", "reference"), [(None, 33), (50, 50)], ids=["none", "stored"])
async def test_a_preset_without_a_reference_volume_plays_the_player_s_own(
    stored: int | None, reference: int
) -> None:
    """The player's reference volume, stored or filled in, plays and keeps the preset selected."""
    config = _DSPConfigStore()
    config.known_players["player-1"] = _player_at(33)
    if stored is not None:
        await config.save_dsp_config(
            "player-1",
            DSPConfig(
                enabled=True, filters=[LoudnessFilter(enabled=False, reference_volume=stored)]
            ),
        )
    preset = await config.save_dsp_presets(
        DSPConfigPreset(name="Late", config=DSPConfig(filters=[LoudnessFilter(enabled=True)]))
    )

    applied = await config.apply_dsp_preset("player-1", str(preset.preset_id))
    resaved = await config.save_dsp_config("player-1", applied)

    assert applied.filters == [LoudnessFilter(enabled=True, reference_volume=reference)]
    assert resaved.preset_id == preset.preset_id


def test_the_dsp_config_id_of_a_player_is_that_of_the_protocol_that_renders_it() -> None:
    """A player streams with the DSP config its rendering protocol resolves to, else its own."""
    config = _DSPConfigStore()
    rendering = SimpleNamespace(dsp_config_id="member-1")
    rendering.resolve_output_protocol = lambda: rendering
    config.known_players["player-1"] = SimpleNamespace(resolve_output_protocol=lambda: rendering)
    # a group protocol whose leader plays its stream
    group = SimpleNamespace(dsp_config_id="group-1", resolve_output_protocol=lambda: rendering)
    config.known_players["group-1"] = SimpleNamespace(resolve_output_protocol=lambda: group)
    config.known_players["player-2"] = SimpleNamespace(resolve_output_protocol=lambda: None)

    assert config.get_player_dsp_config_id("player-1") == "member-1"
    assert config.get_player_dsp_config_id("group-1") == "member-1"
    assert config.get_player_dsp_config_id("player-2") == "player-2"
    assert config.get_player_dsp_config_id("unknown") == "unknown"


@pytest.mark.parametrize("command", ["save", "apply_preset"])
async def test_a_save_marks_the_dsp_live_before_it_is_applied(command: str) -> None:
    """A save marks the DSP config the player streams with, so a stream it restarts sees it."""
    config = _DSPConfigStore()
    rendering = SimpleNamespace(dsp_config_id="member-1")
    rendering.resolve_output_protocol = lambda: rendering
    config.known_players["group-1"] = SimpleNamespace(resolve_output_protocol=lambda: rendering)
    preset = await config.save_dsp_presets(DSPConfigPreset(name="Night", config=DSPConfig()))
    assert preset.preset_id is not None
    marked_when_applied: list[Any] = []

    def _apply(_player_id: str) -> asyncio.Future[float]:
        marked_when_applied.append(config.mark_dsp_live.call_args_list.copy())
        return config.heard_in(0.0)

    config.on_player_dsp_change.side_effect = _apply

    if command == "save":
        await config.save_dsp_config("group-1", DSPConfig(enabled=True))
    else:
        await config.apply_dsp_preset("group-1", preset.preset_id)

    assert marked_when_applied == [[call("member-1")]]


async def test_overlapping_saves_publish_the_stored_config_last() -> None:
    """A save that waits for playback to follow does not publish its config after a newer one."""
    config = _DSPConfigStore()
    first_applies = asyncio.Event()
    newer_saved = asyncio.Event()

    async def _apply(_player_id: str) -> asyncio.Future[float]:
        if not first_applies.is_set():
            first_applies.set()
            await newer_saved.wait()
        return config.heard_in(0.0)

    config.on_player_dsp_change.side_effect = _apply
    older = asyncio.create_task(
        config.save_dsp_config(
            "player-1", DSPConfig(enabled=True, filters=[GainFilter(enabled=True, gain=-4.0)])
        )
    )
    await first_applies.wait()
    await config.save_dsp_config(
        "player-1", DSPConfig(enabled=True, filters=[GainFilter(enabled=True, gain=-12.0)])
    )
    newer_saved.set()
    await older

    published = [
        call.kwargs["data"]
        for call in config.signal_event.call_args_list
        if call.args == (EventType.PLAYER_DSP_CONFIG_UPDATED,)
    ]
    assert published[-1] == config.get_player_dsp_config("player-1")


@pytest.mark.parametrize("command", ["save", "apply_preset"])
async def test_a_save_tells_when_it_is_heard_once_that_is_known(command: str) -> None:
    """The applied event follows once playback tells when the change is heard, and says how soon."""
    config = _DSPConfigStore()
    preset = await config.save_dsp_presets(DSPConfigPreset(name="Night", config=DSPConfig()))
    assert preset.preset_id is not None
    heard: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    config.on_player_dsp_change.side_effect = None
    config.on_player_dsp_change.return_value = heard

    if command == "save":
        await config.save_dsp_config("player-1", DSPConfig(enabled=True))
    else:
        await config.apply_dsp_preset("player-1", preset.preset_id)

    assert config.applied_events() == []
    heard.set_result(config.now + 8.0)
    await asyncio.sleep(0)
    assert config.applied_events() == [("player-1", 8.0)]


@pytest.mark.parametrize("save", ["of a disabled config", "heard already", "that fails to apply"])
async def test_a_save_that_nothing_waits_for_is_told_as_heard_at_once(save: str) -> None:
    """A save sends the applied event with 0 when no change is to come."""
    config = _DSPConfigStore()
    if save == "that fails to apply":
        config.on_player_dsp_change.side_effect = PlayerCommandFailed("no answer")

    saving = config.save_dsp_config("player-1", DSPConfig(enabled=save != "of a disabled config"))
    if save == "that fails to apply":
        with pytest.raises(PlayerCommandFailed):
            await saving
    else:
        await saving
    await asyncio.sleep(0)

    assert config.applied_events() == [("player-1", 0.0)]


async def test_a_save_is_told_as_heard_at_the_deadline_whatever_playback_does() -> None:
    """The applied event is sent with 0 once the time for it is over, also while playback follows."""
    config = _DSPConfigStore()
    following = asyncio.Event()
    followed = asyncio.Event()

    async def _follow_slowly(_player_id: str) -> asyncio.Future[float]:
        following.set()
        await followed.wait()
        return config.heard_in(8.0)

    config.on_player_dsp_change.side_effect = _follow_slowly
    saving = asyncio.create_task(config.save_dsp_config("player-1", DSPConfig(enabled=True)))
    await following.wait()

    (deadline,) = config.timers.values()
    assert deadline.args[0] == DSP_APPLIED_TIMEOUT_SECONDS
    config.fire_timers()
    assert config.applied_events() == [("player-1", 0.0)]

    followed.set()
    await saving
    await asyncio.sleep(0)
    assert config.applied_events() == [("player-1", 0.0)]


async def test_saves_in_a_row_send_the_applied_event_of_the_newest_only() -> None:
    """A save overtaken by a newer one sends no applied event, the newest one sends its own."""
    config = _DSPConfigStore()
    loop = asyncio.get_running_loop()
    older_heard: asyncio.Future[float] = loop.create_future()
    newer_heard: asyncio.Future[float] = loop.create_future()
    config.on_player_dsp_change.side_effect = [older_heard, newer_heard]
    await config.save_dsp_config("player-1", DSPConfig(enabled=True))
    newer = await config.save_dsp_config(
        "player-1", DSPConfig(enabled=True, filters=[GainFilter(enabled=True, gain=-12.0)])
    )

    older_heard.set_result(config.now + 4.0)
    newer_heard.set_result(config.now + 8.0)
    await asyncio.sleep(0)

    assert config.applied_events() == [("player-1", 8.0)]
    events = [call.args[0] for call in config.signal_event.call_args_list]
    # after the config it tells about was published
    assert events[-2:] == [EventType.PLAYER_DSP_CONFIG_UPDATED, EventType.PLAYER_DSP_APPLIED]
    published = [
        call.kwargs["data"]
        for call in config.signal_event.call_args_list
        if call.args == (EventType.PLAYER_DSP_CONFIG_UPDATED,)
    ]
    assert published[-1] == newer


@pytest.mark.parametrize(
    ("removed", "heard_in"),
    [("preset", 0.0), ("impulse response", 8.0), ("impulse response of a disabled config", 0.0)],
)
async def test_a_config_changed_by_a_removal_is_followed_by_its_applied_event(
    tmp_path: Path, removed: str, heard_in: float
) -> None:
    """A player config that a removal changes is published and then told as heard, as a save is."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)
    record = await config.upload_dsp_ir("My Room", base64.b64encode(_wav_bytes(tmp_path)).decode())
    convolution = ConvolutionFilter(enabled=True, ir_id=record["ir_id"])
    preset = await config.save_dsp_presets(
        DSPConfigPreset(name="Room", config=DSPConfig(filters=[convolution]))
    )
    assert preset.preset_id is not None
    await config.apply_dsp_preset("player-1", preset.preset_id)
    if removed == "impulse response of a disabled config":
        disabled = config.get_player_dsp_config("player-1")
        disabled.enabled = False
        await config.save_dsp_config("player-1", disabled)
    await asyncio.sleep(0)
    config.signal_event.reset_mock()
    config.on_player_dsp_change.side_effect = lambda _player_id: config.heard_in(8.0)

    if removed == "preset":
        await config.remove_dsp_preset(preset.preset_id)
    else:
        await config.remove_dsp_ir(record["ir_id"])
    await asyncio.sleep(0)

    events = [
        call.args[0]
        for call in config.signal_event.call_args_list
        if call.kwargs.get("object_id") == "player-1"
    ]
    assert events == [EventType.PLAYER_DSP_CONFIG_UPDATED, EventType.PLAYER_DSP_APPLIED]
    assert config.applied_events() == [("player-1", heard_in)]


async def test_a_removed_impulse_response_does_not_mark_the_dsp_live(tmp_path: Path) -> None:
    """A DSP change that is no save restarts playback without marking the player's DSP live."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)
    record = await config.upload_dsp_ir("My Room", base64.b64encode(_wav_bytes(tmp_path)).decode())
    await config.save_dsp_config(
        "player-1",
        DSPConfig(enabled=True, filters=[ConvolutionFilter(enabled=True, ir_id=record["ir_id"])]),
    )
    config.mark_dsp_live.reset_mock()
    config.on_player_dsp_change.reset_mock()

    await config.remove_dsp_ir(record["ir_id"])

    config.on_player_dsp_change.assert_awaited_once_with("player-1")
    config.mark_dsp_live.assert_not_called()


async def test_apply_missing_preset_fails() -> None:
    """Applying an unknown preset reports invalid input."""
    config = _DSPConfigStore()

    with pytest.raises(KeyError, match="missing"):
        await config.apply_dsp_preset("player-1", "missing")


async def test_preset_setting_update_clears_assignments() -> None:
    """Changing preset settings clears selection without changing player DSP."""
    config = _DSPConfigStore()
    original = DSPConfig(enabled=False, input_gain=-2.0)
    await config.save_dsp_presets(DSPConfigPreset(name="Quiet", preset_id="quiet", config=original))
    await config.apply_dsp_preset("player-1", "quiet")

    await config.save_dsp_presets(
        DSPConfigPreset(
            name="Quieter",
            preset_id="quiet",
            config=DSPConfig(enabled=False, input_gain=-4.0),
        )
    )

    player_config = config.get_player_dsp_config("player-1")
    assert player_config.input_gain == -2.0
    assert player_config.preset_id is None
    config.update_player_dsp_preset.assert_called_with("player-1", None)


async def test_preset_rename_preserves_assignments() -> None:
    """Renaming a preset keeps matching player selections."""
    config = _DSPConfigStore()
    preset_config = DSPConfig(enabled=False, output_gain=-1.0)
    await config.save_dsp_presets(
        DSPConfigPreset(name="Original", preset_id="named", config=preset_config)
    )
    await config.apply_dsp_preset("player-1", "named")

    await config.save_dsp_presets(
        DSPConfigPreset(name="Renamed", preset_id="named", config=preset_config)
    )

    assert config.get_player_dsp_config("player-1").preset_id == "named"


async def test_remove_preset_clears_assignments() -> None:
    """Removing a preset keeps copied values but clears its selection."""
    config = _DSPConfigStore()
    await config.save_dsp_presets(
        DSPConfigPreset(
            name="Night",
            preset_id="night",
            config=DSPConfig(enabled=False, output_gain=-3.0),
        )
    )
    await config.apply_dsp_preset("player-1", "night")

    await config.remove_dsp_preset("night")

    player_config = config.get_player_dsp_config("player-1")
    assert player_config.output_gain == -3.0
    assert player_config.preset_id is None
    assert await config.get_dsp_presets() == []


def _wav_bytes(tmp_path: Path, channels: int = 2, duration: float = 0.1) -> bytes:
    """Generate a short wav with the given channel count and return its raw bytes."""
    wav_path = tmp_path / f"source_{channels}ch_{duration}s.wav"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=1000:duration={duration}:sample_rate=48000",
            "-ac",
            str(channels),
            str(wav_path),
        ],
        check=True,
        capture_output=True,
    )
    return wav_path.read_bytes()


def _silent_flac_bytes(tmp_path: Path, duration: float) -> bytes:
    """Generate a silent flac of the given length, which compresses to very little."""
    flac_path = tmp_path / f"silence_{duration}s.flac"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-t",
            str(duration),
            "-c:a",
            "flac",
            str(flac_path),
        ],
        check=True,
        capture_output=True,
    )
    return flac_path.read_bytes()


async def test_upload_list_and_remove_ir(tmp_path: Path) -> None:
    """An uploaded impulse response is stored, listed and then removed."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)

    data = base64.b64encode(_wav_bytes(tmp_path)).decode()
    record = await config.upload_dsp_ir("My Room", data)

    ir_id = record["ir_id"]
    assert record["name"] == "My Room"
    assert record["sample_rate"] == 48000
    assert record["channels"] == 2
    assert (tmp_path / "dsp_irs" / f"{ir_id}.wav").is_file()
    assert config.get_dsp_irs() == [record]

    await config.remove_dsp_ir(ir_id)
    assert config.get_dsp_irs() == []
    assert not (tmp_path / "dsp_irs" / f"{ir_id}.wav").exists()


async def test_ir_changes_signal_event(tmp_path: Path) -> None:
    """Uploading or removing an impulse response announces the resulting library."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)

    data = base64.b64encode(_wav_bytes(tmp_path)).decode()
    record = await config.upload_dsp_ir("My Room", data)
    config.signal_event.assert_called_once_with(EventType.DSP_IRS_UPDATED, data=[record])

    config.signal_event.reset_mock()
    await config.remove_dsp_ir(record["ir_id"])
    config.signal_event.assert_called_once_with(EventType.DSP_IRS_UPDATED, data=[])


async def test_remove_unused_ir_signals_event(tmp_path: Path) -> None:
    """Removing an IR that no player or preset uses still announces the change."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)
    await config.save_dsp_config("player-1", DSPConfig(enabled=True, output_gain=-3.0))

    data = base64.b64encode(_wav_bytes(tmp_path)).decode()
    unused = await config.upload_dsp_ir("Unused", data)
    config.signal_event.reset_mock()

    await config.remove_dsp_ir(unused["ir_id"])

    config.signal_event.assert_called_once_with(EventType.DSP_IRS_UPDATED, data=[])


async def test_upload_ir_rejects_non_audio(tmp_path: Path) -> None:
    """Uploading data that is not decodable audio raises and stores nothing."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)

    data = base64.b64encode(b"this is not an audio file").decode()
    with pytest.raises(InvalidDataError):
        await config.upload_dsp_ir("bad", data)

    assert config.get_dsp_irs() == []
    # the transcode failure must not leave a stored wav or upload temp file behind
    assert list((tmp_path / "dsp_irs").glob("*")) == []


async def test_upload_ir_rejects_multichannel_file(tmp_path: Path) -> None:
    """A file with more than two channels is rejected rather than silently downmixed."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)

    data = base64.b64encode(_wav_bytes(tmp_path, channels=4)).decode()
    with pytest.raises(InvalidDataError, match="only mono and stereo"):
        await config.upload_dsp_ir("true stereo", data)

    assert config.get_dsp_irs() == []
    assert list((tmp_path / "dsp_irs").glob("*")) == []


async def test_upload_ir_rejects_long_file(tmp_path: Path) -> None:
    """An impulse response longer than the limit is rejected, as afir would fail on it."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)

    data = base64.b64encode(_wav_bytes(tmp_path, duration=MAX_IR_SECONDS + 1)).decode()
    with pytest.raises(InvalidDataError, match="seconds"):
        await config.upload_dsp_ir("too long", data)

    assert config.get_dsp_irs() == []
    assert list((tmp_path / "dsp_irs").glob("*")) == []


async def test_upload_ir_transcode_is_length_bounded(tmp_path: Path) -> None:
    """A tiny but very long upload is truncated on the way in, not written out in full."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)

    data = base64.b64encode(_silent_flac_bytes(tmp_path, duration=3600)).decode()
    with pytest.raises(InvalidDataError) as excinfo:
        await config.upload_dsp_ir("very long", data)

    # an unbounded transcode would report the source length, after writing gigabytes
    reported = re.search(r"is ([\d.]+) seconds", str(excinfo.value))
    assert reported is not None
    assert float(reported.group(1)) <= MAX_IR_SECONDS + 1

    assert list((tmp_path / "dsp_irs").glob("*")) == []


async def test_upload_ir_cleans_up_after_an_unexpected_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure the upload does not anticipate still leaves no orphaned file behind."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)
    monkeypatch.setattr(
        "music_assistant.controllers.config.dsp.async_parse_tags",
        AsyncMock(side_effect=RuntimeError("boom")),
    )

    data = base64.b64encode(_wav_bytes(tmp_path)).decode()
    with pytest.raises(RuntimeError):
        await config.upload_dsp_ir("broken", data)

    assert config.get_dsp_irs() == []
    assert list((tmp_path / "dsp_irs").glob("*")) == []


async def test_remove_ir_with_nothing_to_remove_is_a_no_op(tmp_path: Path) -> None:
    """An id with neither a record nor a file leaves the library untouched and silent."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)

    await config.remove_dsp_ir("abc123")

    config.signal_event.assert_not_called()


async def test_remove_ir_drops_record_with_unusable_id(tmp_path: Path) -> None:
    """A stored id that no longer passes validation can still be removed from the library."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)
    config.set("player_dsp_irs", {"Legacy ID": {"ir_id": "Legacy ID", "name": "old"}})

    await config.remove_dsp_ir("Legacy ID")

    assert config.get_dsp_irs() == []


@pytest.mark.parametrize("evil_id", ["../evil", "../../etc/cron.d/x", "/etc/passwd", "a/b"])
async def test_remove_ir_rejects_path_traversal(tmp_path: Path, evil_id: str) -> None:
    """A crafted ir_id cannot delete a file outside the impulse response directory."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)
    # a sentinel file the traversal ids above would resolve to if unguarded
    sentinel = tmp_path / "evil.wav"
    sentinel.write_text("keep me")

    with pytest.raises(InvalidDataError):
        await config.remove_dsp_ir(evil_id)

    assert sentinel.exists()


async def test_upload_ir_rejects_oversized_file(tmp_path: Path) -> None:
    """An upload larger than the size limit is rejected before it is written."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)

    oversized = base64.b64encode(b"\x00" * (MAX_IR_BYTES + 1)).decode()
    with pytest.raises(InvalidDataError):
        await config.upload_dsp_ir("too big", oversized)

    assert config.get_dsp_irs() == []


async def test_save_dsp_config_rejects_unknown_ir() -> None:
    """A player config naming an impulse response this server does not hold is refused."""
    config = _DSPConfigStore()

    with pytest.raises(InvalidDataError, match="Unknown impulse response"):
        await config.save_dsp_config(
            "player-1",
            DSPConfig(enabled=True, filters=[ConvolutionFilter(enabled=True, ir_id="gone")]),
        )

    assert config.get_player_dsp_config("player-1").filters == [
        GainFilter(enabled=True),
        SafetyLimiterFilter(enabled=True),
    ]


async def test_save_dsp_preset_rejects_unknown_ir() -> None:
    """A preset naming an impulse response this server does not hold is refused."""
    config = _DSPConfigStore()

    with pytest.raises(InvalidDataError, match="Unknown impulse response"):
        await config.save_dsp_presets(
            DSPConfigPreset(
                name="Room",
                preset_id="room",
                config=DSPConfig(
                    enabled=True, filters=[ConvolutionFilter(enabled=True, ir_id="gone")]
                ),
            )
        )

    assert await config.get_dsp_presets() == []


async def test_save_rejects_unknown_ir_of_a_speaker() -> None:
    """A config or preset naming an impulse response of a speaker that is not held is refused."""
    config = _DSPConfigStore()
    dsp_config = DSPConfig(
        enabled=True,
        filters=[ConvolutionFilter(enabled=True, per_channel_irs={AudioChannel.FC: "gone"})],
    )

    with pytest.raises(InvalidDataError, match="Unknown impulse response"):
        await config.save_dsp_config("player-1", dsp_config)
    with pytest.raises(InvalidDataError, match="Unknown impulse response"):
        await config.save_dsp_presets(
            DSPConfigPreset(name="Room", preset_id="room", config=dsp_config)
        )

    assert config.get_player_dsp_config("player-1").filters == [
        GainFilter(enabled=True),
        SafetyLimiterFilter(enabled=True),
    ]
    assert await config.get_dsp_presets() == []


async def test_save_dsp_config_allows_blank_ir() -> None:
    """A convolution filter with nothing selected yet still saves, as removal leaves it blank."""
    config = _DSPConfigStore()

    saved = await config.save_dsp_config(
        "player-1",
        DSPConfig(enabled=True, filters=[ConvolutionFilter(enabled=True, ir_id="")]),
    )

    saved_filter = saved.filters[0]
    assert isinstance(saved_filter, ConvolutionFilter)
    assert saved_filter.ir_id == ""


async def test_remove_ir_clears_references(tmp_path: Path) -> None:
    """Removing an IR blanks its id from any player config or preset that used it."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)
    config.set("player_dsp_irs", {"abc123": {"ir_id": "abc123", "name": "Room"}})
    await config.save_dsp_config(
        "player-1",
        DSPConfig(
            enabled=True,
            filters=[ConvolutionFilter(enabled=True, ir_id="abc123", gain=2.0)],
        ),
    )
    await config.save_dsp_presets(
        DSPConfigPreset(
            name="Room",
            preset_id="room",
            config=DSPConfig(
                enabled=True,
                filters=[ConvolutionFilter(enabled=True, ir_id="abc123")],
            ),
        )
    )

    config.signal_event.reset_mock()

    await config.remove_dsp_ir("abc123")

    signalled = [call.args[0] for call in config.signal_event.call_args_list]
    assert EventType.PLAYER_DSP_CONFIG_UPDATED in signalled
    # the blanked preset must be announced too, or a client keeps offering the deleted IR
    assert EventType.DSP_PRESETS_UPDATED in signalled
    player_filter = config.get_player_dsp_config("player-1").filters[0]
    assert isinstance(player_filter, ConvolutionFilter)
    assert player_filter.ir_id == ""
    assert player_filter.gain == 2.0
    preset_filter = (await config.get_dsp_presets())[0].config.filters[0]
    assert isinstance(preset_filter, ConvolutionFilter)
    assert preset_filter.ir_id == ""


async def test_remove_ir_drops_the_speakers_that_used_it(tmp_path: Path) -> None:
    """Removing an IR takes the speakers that used it out of the impulse responses per speaker."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)
    config.set(
        "player_dsp_irs",
        {"abc123": {"ir_id": "abc123", "name": "Room"}, "def456": {"ir_id": "def456", "name": "C"}},
    )
    await config.save_dsp_config(
        "player-1",
        DSPConfig(
            enabled=True,
            filters=[
                ConvolutionFilter(
                    enabled=True,
                    per_channel_irs={
                        AudioChannel.SL: "abc123",
                        AudioChannel.SR: "abc123",
                        AudioChannel.FC: "def456",
                    },
                )
            ],
        ),
    )

    await config.remove_dsp_ir("abc123")

    player_filter = config.get_player_dsp_config("player-1").filters[0]
    assert isinstance(player_filter, ConvolutionFilter)
    assert player_filter.per_channel_irs == {AudioChannel.FC: "def456"}
    assert player_filter.ir_id == ""


async def test_remove_ir_rebuilds_the_stream_of_an_affected_player(tmp_path: Path) -> None:
    """Blanking a convolution filter reapplies the DSP, as a saved config change would."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)
    config.set("player_dsp_irs", {"abc123": {"ir_id": "abc123", "name": "Room"}})
    await config.save_dsp_config(
        "player-1",
        DSPConfig(enabled=True, filters=[ConvolutionFilter(enabled=True, ir_id="abc123")]),
    )
    await config.save_dsp_config("player-2", DSPConfig(enabled=True, output_gain=-3.0))
    config.on_player_dsp_change.reset_mock()

    await config.remove_dsp_ir("abc123")

    config.on_player_dsp_change.assert_awaited_once_with("player-1")


async def test_remove_ir_leaves_a_disabled_player_dsp_alone(tmp_path: Path) -> None:
    """A player with DSP switched off hears nothing different, so it is not restarted."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)
    config.set("player_dsp_irs", {"abc123": {"ir_id": "abc123", "name": "Room"}})
    await config.save_dsp_config(
        "player-1",
        DSPConfig(enabled=False, filters=[ConvolutionFilter(enabled=True, ir_id="abc123")]),
    )
    config.on_player_dsp_change.reset_mock()

    await config.remove_dsp_ir("abc123")

    config.on_player_dsp_change.assert_not_awaited()


async def test_a_save_made_while_an_impulse_response_is_removed_is_kept(tmp_path: Path) -> None:
    """Removing an impulse response does not write over a config saved while it goes on."""
    config = _DSPConfigStore()
    config.mass.storage_path = str(tmp_path)
    record = await config.upload_dsp_ir("My Room", base64.b64encode(_wav_bytes(tmp_path)).decode())
    with_ir = DSPConfig(
        enabled=True, filters=[ConvolutionFilter(enabled=True, ir_id=record["ir_id"])]
    )
    await config.save_dsp_config("player-1", with_ir)
    await config.save_dsp_config("player-2", with_ir)
    newer = DSPConfig(enabled=True, filters=[GainFilter(enabled=True, gain=-12.0)])

    async def _apply(player_id: str) -> asyncio.Future[float]:
        if player_id == "player-1":
            await config.save_dsp_config("player-2", newer)
        return config.heard_in(0.0)

    config.on_player_dsp_change.side_effect = _apply
    config.signal_event.reset_mock()

    await config.remove_dsp_ir(record["ir_id"])

    assert config.get_player_dsp_config("player-2") == newer
    published = [
        call.kwargs["data"]
        for call in config.signal_event.call_args_list
        if call.args == (EventType.PLAYER_DSP_CONFIG_UPDATED,)
        and call.kwargs["object_id"] == "player-2"
    ]
    assert published == [newer]
