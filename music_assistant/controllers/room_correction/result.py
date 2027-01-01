"""The result of a room correction session: design, preview, level match and saving."""

from __future__ import annotations

import asyncio
import os
from collections import Counter
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any

import numpy as np
from music_assistant_models.dsp import AudioChannel, ParametricEQBand, ParametricEQBandType
from music_assistant_models.enums import EventType, PlaybackState
from music_assistant_models.errors import (
    ActionUnavailable,
    InvalidCommand,
    InvalidDataError,
)
from music_assistant_models.room_correction import (
    RoomCorrectionAboutRoom,
    RoomCorrectionDesign,
    RoomCorrectionMode,
    RoomCorrectionOption,
    RoomCorrectionProgress,
    RoomCorrectionProgressStage,
    RoomCorrectionResult,
    RoomCorrectionRoomChannel,
    RoomCorrectionSound,
    RoomCorrectionSoundPreset,
    RoomCorrectionSpotStatus,
    RoomCorrectionSummary,
    RoomCorrectionVariant,
    RoomCorrectionVariantInfo,
)

from music_assistant.helpers.dsp import (
    RoomCorrectionPreview,
    RoomCorrectionStage,
    VirtualBass,
    has_subwoofer,
)
from music_assistant.helpers.room_correction.target import (
    SPREAD_MIN_SPOTS,
    TARGET_PRESETS,
    sound_target,
)

from . import audio_utils
from .constants import (
    ANALYSIS_SAMPLE_RATE,
    ENDED_STATES,
    IDLE_STATES,
    MIN_SPOTS_FOR_RESULT,
    PHASE_VARIANTS,
    RECOMMENDED_VARIANT,
    REFERENCE_COMBINE_SECONDS,
    REFERENCE_DESIGN_SECONDS,
    RESULT_STATES,
    SOUND_MAX_DB,
    SOUND_STEP_DB,
    VARIANTS,
    VIRTUAL_BASS_CUTOFF_HZ,
    VIRTUAL_BASS_OPTION,
    ErrorCode,
    SessionState,
    api_error,
    lost_command_as_error,
)
from .engine import DesignOptions, arrival_delays_s, is_quick
from .measuring import Measuring, stage_progress
from .models import ProfileCorrection, ProfileDetails, ProfilePeq, StoredRoom

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import numpy.typing as npt
    from music_assistant_models.event import MassEvent
    from music_assistant_models.room_correction import RoomCorrectionSession as SessionModel

    from music_assistant.helpers.room_correction.models import PEQBand
    from music_assistant.helpers.room_correction.target import TargetCurve

    from .engine import RoomResult, VersionDesign
    from .models import ResultData, StoredProfile


@dataclass(frozen=True)
class Sound:
    """The sound setting of a result: a target preset with bass and treble on top."""

    preset: RoomCorrectionSoundPreset = RoomCorrectionSoundPreset.NEUTRAL
    bass_db: float = 0.0
    treble_db: float = 0.0

    def target(self) -> TargetCurve:
        """Return the design target of this sound."""
        return sound_target(self.preset, self.bass_db, self.treble_db)

    def to_model(self) -> RoomCorrectionSound:
        """Return the sound as the API sends it."""
        return RoomCorrectionSound(
            preset=self.preset, bass_db=self.bass_db, treble_db=self.treble_db
        )


# a version as designed for a sound and design options
type DesignKey = tuple[RoomCorrectionVariant, Sound, DesignOptions]


def _without_virtual_bass(key: DesignKey) -> DesignKey:
    """Return the key a version is designed under, which virtual bass makes no difference to."""
    variant, sound, options = key
    return variant, sound, replace(options, virtual_bass=False)


class StaleDesign(Exception):
    """A design that nobody wanted any more when its turn came."""


class Result(Measuring):
    """The result of a session: its design, its preview and the profile a version is saved as."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the result of the session, with nothing computed yet."""
        super().__init__(*args, **kwargs)
        # the profile an edit session changes
        self.profile_id: str | None = None
        self.sound = Sound()
        self.options = DesignOptions()
        # the cutoff of the virtual bass for the measured speakers, None when they play deep enough
        self._virtual_bass_cutoff_hz: float | None = None
        # the version a change of the sound or the options designs first
        self.selected = RECOMMENDED_VARIANT
        self.preview: RoomCorrectionVariant | None = None
        # music the player starts while the result shows plays with the selected version, or with
        # none in the edit of a profile saved as off, until a preview command
        self._auto_preview = False
        self._opened_off = False
        # whether the player played at its last update while the result shows
        self._was_playing = False
        # the profile an edit session changes
        self._edited: StoredProfile | None = None
        # the stages of a computation with the seconds each is expected to take, and the one
        # running since when
        self._plan: list[tuple[RoomCorrectionProgressStage, float]] = []
        self._plan_stage = 0
        self._stage_started = 0.0
        # the result without what depends on the design, and the room state it is designed from
        self._data: ResultData | None = None
        # opaque to the session, only the engine reads it
        self._room_state: Any = None
        # the designs, their levels, their tasks and who asked for them are kept without virtual bass
        self._designs: dict[DesignKey, VersionDesign] = {}
        self._levels: dict[DesignKey, float] = {}
        # the loudness of the quietest version as first designed, a saved version plays at it
        self._loudness_db: float | None = None
        self._design_tasks: dict[DesignKey, asyncio.Task[VersionDesign]] = {}
        # how many callers wait for or work with each design, one without any may go stale
        self._asked: Counter[DesignKey] = Counter()
        # the sound and options the result is being designed for, ahead of a change in progress
        self._target: tuple[Sound, DesignOptions] = (self.sound, self.options)
        self._design_count = 0
        self._background: asyncio.Task[None] | None = None
        # the design the running preview plays
        self._preview_key: DesignKey | None = None
        self._preview_stages: dict[DesignKey, RoomCorrectionStage | None] = {}
        self._preview_files = 0
        # changes on every preview command, so one that finishes late leaves the newer alone
        self._preview_seq = 0
        # the last preview switch waits for the event that tells when it is heard, and the
        # loop time that event told
        self._switch_pending = False
        self._heard_at = 0.0
        # lets go of the hold that keeps the player's DSP live
        self._release_dsp_live: Callable[[], None] | None = None
        # why the player could not play the session when the result was last sent
        self._unplayable: ErrorCode | None = None
        # set once a save ends the preview, the session closes then and takes no new preview
        self._saving = False
        self._unsubscribe: Callable[[], None] | None = None

    @property
    def unsaved(self) -> bool:
        """Return True for the result of a measurement that is not saved as a profile."""
        return self.state == SessionState.RESULT and self.profile_id is None

    @property
    def can_finish(self) -> bool:
        """Return True when the result can be computed from the spots measured so far."""
        return (
            self.state in (SessionState.WAITING_FOR_MIC, *IDLE_STATES)
            and self._spot_to_repeat is None
            and self._spots_kept >= MIN_SPOTS_FOR_RESULT
        )

    @property
    def result(self) -> RoomCorrectionResult | None:
        """Return the result for the current sound and options, None before there is one."""
        if self._data is None:
            return None
        data = self._data
        timing_refused = self._refusal(RoomCorrectionVariant.BASS_TIMING, self.options) in (
            ErrorCode.ROOM_MODE,
            ErrorCode.QUICK,
        )
        return RoomCorrectionResult(
            variants={
                variant.value: RoomCorrectionVariantInfo(
                    not_allowed=self._refusal(variant, self.options)
                )
                for variant in VARIANTS
            },
            summary=self._summary(self._design_key(self.selected)),
            about_room=self._about_room(self._design_key(self.selected)),
            quieter_db={
                variant.value: self.quieter_db(key)
                for variant in VARIANTS
                if (key := self._design_key(variant)) in self._designs
            },
            recommended=RECOMMENDED_VARIANT,
            selected=self.selected,
            design=RoomCorrectionDesign(
                sound=self.sound.to_model(), options=self.options.by_option()
            ),
            available_options=self._available_options(),
            default_options=self._default_options().by_option(),
            quick=is_quick(data.spots, self.options),
            follows_speaker=self.engine.follows_speaker(self._room_state, self.options),
            timing=None if timing_refused else data.timing,
            ringing=data.ringing,
            centering=data.centering,
            reflections=data.reflections,
            speaker_bass=data.speaker_bass,
            early_sound=data.early_sound,
        )

    def snapshot(self) -> SessionModel:
        """Return the session as the API sends it."""
        return replace(
            super().snapshot(),
            can_finish=self.can_finish,
            result=self.result,
            profile_id=self.profile_id,
            preview=self.preview,
            preview_switching=self._switching,
        )

    def hold_dsp_live(self) -> None:
        """Let the player's streams follow every switch of the session without a restart."""
        if self._release_dsp_live is None and self.state not in ENDED_STATES:
            self._release_dsp_live = self.mass.streams.audio.hold_dsp_live(self.player_id)

    def release_dsp_live(self) -> None:
        """Let go of the hold that keeps the player's DSP live."""
        if (release := self._release_dsp_live) is not None:
            self._release_dsp_live = None
            release()

    def finish(self) -> None:
        """Compute the result from the spots measured so far, also without a microphone."""
        self._require_state((SessionState.WAITING_FOR_MIC, *IDLE_STATES))
        if self._spot_to_repeat is not None:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        if self._spots_kept < MIN_SPOTS_FOR_RESULT:
            raise api_error(ActionUnavailable, ErrorCode.TOO_FEW_SPOTS)
        self._start(self._compute)

    def skip_spot(self) -> None:
        """Leave out the current spot, which computes the result when it was the last."""
        super().skip_spot()
        if self.next_spot >= self.spots_max:
            self._start(self._compute)

    def continue_anyway(self) -> None:
        """Go past a refused phone check or spot, which computes the result after the last spot."""
        super().continue_anyway()
        if self.next_spot >= self.spots_max:
            self._start(self._compute)

    async def set_design(
        self,
        sound: RoomCorrectionSound | None = None,
        options: dict[str, bool] | None = None,
    ) -> None:
        """
        Change the sound setting and design options the result is designed for.

        Returns once the selected version is designed, a running preview switches to it.
        The other versions follow in the background.

        :param sound: The sound setting, None to keep it.
        :param options: The design options to change, the others keep their value.
        """
        self._require_state(RESULT_STATES)
        # a change builds on the one still being designed, which it replaces
        target_sound, target_options = self._target
        new_sound = target_sound if sound is None else _checked_sound(sound)
        new_options = replace(target_options, **self._overrides(options))
        new_sound = self._offered_sound(new_sound, new_options)
        turns_on = new_options.pair_cancel and not target_options.pair_cancel
        if turns_on and (refusal := self._pair_cancel_refusal()):
            raise api_error(ActionUnavailable, refusal)
        if (new_sound, new_options) == self._target == (self.sound, self.options):
            return
        await self._redesign(new_sound, new_options, None)

    async def set_preview(
        self,
        variant: RoomCorrectionVariant | None,
        options: dict[str, bool] | None = None,
    ) -> None:
        """
        Let the player play a version in place of its room correction, or end the preview.

        The playing stream switches to it without a gap. Playback restarts only for a stream
        that started before the session held the player's DSP live.

        :param variant: The version, None to end the preview.
        :param options: Design options that differ from the result's for this preview only.
        """
        if variant is None:
            await self.end_preview()
            return
        self._require_state(RESULT_STATES)
        self._require_playable()
        overrides = self._overrides(options)
        self._check_choice(variant, replace(self.options, **overrides))
        await self._play(variant, overrides)
        # a preview with options, also with none changed, leaves the choice alone
        if options is None and variant not in (RoomCorrectionVariant.OFF, self.selected):
            # design the version for options that changed while the preview started
            while (
                self.preview == variant and (key := self._design_key(variant)) not in self._designs
            ):
                await self._design(key)
            # a preview command that came in meanwhile chose what plays, and the selection with it
            if self.preview == variant:
                self.selected = variant
                self._notify()

    async def end_preview(self, follow: bool = True) -> None:
        """
        Return the player to its stored room correction.

        :param follow: Let playback follow at once (off when a save follows, which does).
        """
        self._auto_preview = False
        if self.preview is None:
            return
        self._preview_seq += 1
        self.preview = None
        self._preview_key = None
        self._forget_switch()
        self.mass.streams.audio.set_room_correction_preview(self.player_id, None)
        try:
            if follow:
                await self._follow_switch()
        finally:
            # the preview is over, also when playback failed to follow
            self._notify()

    async def end_preview_for_save(self) -> None:
        """End the preview for a save, which closes the session, and refuse every later one."""
        self._saving = True
        await self.end_preview(follow=False)

    async def profile(
        self,
        variant: RoomCorrectionVariant,
        options: dict[str, bool] | None = None,
    ) -> tuple[ProfileDetails, bytes, StoredRoom]:
        """
        Return what a profile of a version stores: details, taps as WAV and the room to redesign.

        :param variant: The version.
        :param options: Design options that differ from the result's, like in a preview.
        """
        self._require_state(RESULT_STATES)
        overrides = self._overrides(options)
        key = self._key(variant, overrides)
        self._check_choice(variant, key[2])
        assert self._data is not None
        # a design change that ends meanwhile would drop the level of the version
        with self._holding(key):
            design = await self._design(key)
            level_match_db = self.level_match_gain(key)
            taps, sample_rate, delay = await self._correction(key) or (
                np.ones((1, 1)),
                ANALYSIS_SAMPLE_RATE,
                0,
            )
        wav = await asyncio.to_thread(audio_utils.wav_bytes, taps.astype(np.float32), sample_rate)
        virtual_bass = self._virtual_bass(key)
        # an edit keeps the measurement of the profile it changes
        edited = self._edited
        details = ProfileDetails(
            session_id=edited.session_id if edited else self.session_id,
            test_volume=edited.test_volume if edited else self.volume or None,
            variant=variant,
            sound=key[1].to_model(),
            options=key[2].by_option(),
            level_match_db=round(level_match_db, 2),
            peq=(
                ProfilePeq(
                    bands=[_eq_band(band) for band in design.peq_bands],
                    preamp_db=design.peq_preamp_db,
                    channel_gain_db=design.peq_channel_gain_db,
                )
                if variant == RoomCorrectionVariant.PARAMETRIC
                else None
            ),
            correction=ProfileCorrection(
                sample_rate=sample_rate, channels=taps.shape[1], delay_samples=delay
            ),
            virtual_bass_cutoff_hz=virtual_bass.cutoff if virtual_bass else None,
        )
        return details, wav, await self._room(key[2])

    async def open_profile(self, profile: StoredProfile, room: StoredRoom) -> None:
        """
        Open the room of a saved profile with what the profile plays, not shown to anyone yet.

        :param profile: The profile to change.
        :param room: What its room.json holds.
        :raises ValueError: When the room cannot be designed from.
        """
        self.profile_id = profile.profile_id
        self._edited = profile
        await self._open_room(room, profile.sound, profile.playing_options, profile.variant)
        # another version can read the limit of the speakers differently
        if profile.virtual_bass_cutoff_hz is not None:
            self._virtual_bass_cutoff_hz = profile.virtual_bass_cutoff_hz

    async def show_profile(self) -> None:
        """Show the opened profile as a result to change, playing on music that plays already."""
        self._show_result()
        self._design_ahead()
        self._auto_preview = True
        if self._player_playing():
            await self._preview_selected()

    def level_match_gain(self, key: DesignKey) -> float:
        """Return the gain that plays a designed version as loud as the result's reference."""
        assert self._loudness_db is not None
        # a design quieter than the reference is not boosted, so it cannot clip
        return min(0.0, self._loudness_db - self._level_db(key))

    def quieter_db(self, key: DesignKey) -> float:
        """Return how many dB quieter a design plays once saved than the player without it."""
        assert self._data is not None
        off_db = audio_utils.variant_level_db(
            self._data.freq_hz,
            {channel: data.before_db for channel, data in self._data.channels.items()},
        )
        return round(off_db - self._level_db(key) - self.level_match_gain(key), 1)

    async def remove_previews(self) -> None:
        """Delete the taps written for previews and stop designing."""
        if self._background is not None:
            self._background.cancel()
        paths = [stage.ir_path for stage in self._preview_stages.values() if stage]
        self._preview_stages = {}
        await self._delete_files(paths)

    async def delete_folder(self) -> None:
        """Delete the session folder, a later preview writes its taps into a new one."""
        self._preview_stages = {}
        await super().delete_folder()

    async def close_saved(self) -> None:
        """End the session of a result that was saved as a profile."""
        self._stop_following()
        self._set_state(SessionState.APPLIED)
        await self._end_capture({"type": "done"})

    async def _run_spot(self) -> None:
        """Record the current spot, and compute the result when it was the last."""
        await super()._run_spot()
        if self.next_spot >= self.spots_max:
            await self._compute()

    def _spot_done(self) -> None:
        """Wait for the next spot, unless the last one is measured and the result comes next."""
        if self.next_spot < self.spots_max:
            super()._spot_done()

    async def _stop(self, resume_music: bool) -> None:
        """
        Stop whatever runs and put the player back as it was, without a preview.

        :param resume_music: Also resume the music that measuring stopped.
        """
        self._stop_following()
        await super()._stop(resume_music)
        try:
            await self.end_preview()
        # the session still has to end and tell its clients
        except Exception as err:  # noqa: BLE001
            self.logger.warning(
                "Could not return player %s from its preview while it plays: %s",
                self.player_id,
                err,
            )
        self._forget_switch()

    async def _compute(self) -> None:
        """Combine the measured spots and design every variant, once every spot is analyzed."""
        now = asyncio.get_running_loop().time()
        self._start_plan(
            [
                (RoomCorrectionProgressStage.ANALYZING, self._analyses_end(now) - now),
                (
                    RoomCorrectionProgressStage.COMBINING,
                    self._seconds(REFERENCE_COMBINE_SECONDS),
                ),
                (
                    RoomCorrectionProgressStage.DESIGNING,
                    self._seconds(REFERENCE_DESIGN_SECONDS),
                ),
            ]
        )
        self._set_state(SessionState.COMPUTING)
        if self._analyses:
            await asyncio.wait(self._analyses)
            self._analyses = []
        if self._spot_to_repeat is not None:
            self._advance()
            self._set_state(self._idle_state())
            return
        await self._end_measuring()
        if len(self._spots_ok) < MIN_SPOTS_FOR_RESULT:
            self.error = ErrorCode.TOO_FEW_SPOTS
            self._set_state(SessionState.FAILED)
            await self._end_capture({"type": "error", "code": self.error})
            return
        indexes = sorted(self._spots_ok)
        self._enter_stage(RoomCorrectionProgressStage.COMBINING)
        capture = self._capture_snapshot()
        room = await self.controller.run_engine(
            partial(
                self.engine.compute_result,
                self._spots_ok,
                capture.platform if capture else None,
                self.mode,
                calibration=self._calibration_curve,
                on_designing=self._on_designing,
            )
        )
        for dropped in room.spots_dropped:
            entry = next(item for item in self.spots if item.index == indexes[dropped])
            self._record_spot(entry.index, RoomCorrectionSpotStatus.DROPPED, entry.issues)
        await self._set_result(room)
        # as the model sends it, whose keys are plain strings
        await self._store("result", data=self.snapshot().to_dict()["result"])
        self._auto_preview = True
        self._show_result()
        await self._preview_resumed_music()
        self._design_ahead()
        await self._end_capture({"type": "done"})

    async def _set_result(self, room: RoomResult) -> None:
        """Make a room the session's result, with its versions designed for the defaults."""
        await self._open_result(room.data, room.state)
        self.options = self._default_options()
        self._target = (self.sound, self.options)
        for variant, design in room.designs.items():
            self._add_design((variant, Sound(), DesignOptions()), design)
        self._loudness_db = min(
            self._levels[(variant, Sound(), DesignOptions())] for variant in room.designs
        )

    async def _open_room(
        self,
        room: StoredRoom,
        sound: RoomCorrectionSound,
        options: dict[str, bool],
        variant: RoomCorrectionVariant,
    ) -> None:
        """
        Open a stored room with the sound, design options and version it was left at.

        :param room: What a room.json holds.
        :param sound: The sound setting, unchecked.
        :param options: The design options, unchecked.
        :param variant: The selected version, unchecked.
        :raises ValueError: When the room cannot be designed from.
        """
        state = await asyncio.to_thread(self.engine.load_room, room.engine)
        self._loudness_db = room.loudness_reference_db
        await self._open_result(room.result, state)
        with suppress(InvalidDataError):
            self.sound = _checked_sound(sound)
        with suppress(InvalidDataError):
            self.options = replace(DesignOptions(), **_option_overrides(options))
        if self.options.pair_cancel and self._pair_cancel_refusal() == ErrorCode.NO_PAIR_CANCEL:
            self.options = replace(self.options, pair_cancel=False)
        self.sound = self._offered_sound(self.sound, self.options)
        if (
            variant in VARIANTS
            and variant != RoomCorrectionVariant.OFF
            and self._refusal(variant) is None
        ):
            self.selected = variant
        self._opened_off = variant == RoomCorrectionVariant.OFF
        self._target = (self.sound, self.options)
        versions = list(dict.fromkeys((RoomCorrectionVariant.OFF, self.selected)))
        for version in versions:
            await self._design(self._key(version))

    async def _preview_resumed_music(self) -> None:
        """Play the selected version on the music that measuring resumed, while it still plays."""
        resumed, self._resumed = self._resumed, False
        queue = self.mass.player_queues.get_active_queue(self.player_id)
        # a source that is no queue leaves the queue of the player idle
        queue_plays = queue is not None and queue.state == PlaybackState.PLAYING
        if resumed and (queue_plays or self._player_playing()):
            await self._preview_selected()

    async def _preview_selected(self) -> None:
        """Play the selected version, or off as saved, leaving later music alone when it cannot start."""
        variant = RoomCorrectionVariant.OFF if self._opened_off else self.selected
        try:
            self._require_playable()
            self._check_choice(variant, self.options)
        except ActionUnavailable:
            return
        try:
            await self._play(variant, {})
        # a finished measurement is not lost to its preview, whatever goes wrong in it
        except Exception:
            self._auto_preview = False
            self.logger.exception("Could not start the preview of session %s", self.session_id)

    async def _open_result(self, data: ResultData, state: Any) -> None:
        """Make a result the session's."""
        low_limit = await self.controller.run_engine(partial(self.engine.bass_limit_hz, state))
        low, high = VIRTUAL_BASS_CUTOFF_HZ
        self._virtual_bass_cutoff_hz = round(min(low_limit, high), 1) if low_limit >= low else None
        self._data = data
        self._room_state = state

    def _show_result(self) -> None:
        """Move to the result state and follow the player's grouping and playback from then on."""
        if self._unsubscribe is None:
            self._was_playing = self._player_playing()
            self._unplayable = self.unplayable_reason
            if self._unplayable is not None:
                self.error = self._unplayable
            # a save of the output channels changes nothing the player reports
            self._unsubscribe = self.mass.subscribe(
                self._on_player_event,
                (
                    EventType.PLAYER_UPDATED,
                    EventType.PLAYER_DSP_APPLIED,
                    EventType.PLAYER_CONFIG_UPDATED,
                ),
                self.player_id,
            )
        self._set_state(SessionState.RESULT)

    def _on_player_event(self, event: MassEvent) -> None:
        """Follow the player while the result shows: a heard switch, what it can play, new music."""
        if event.event == EventType.PLAYER_DSP_APPLIED:
            if self._switch_pending:
                self._switch_pending = False
                self._heard_at = asyncio.get_running_loop().time() + event.data
                self.mass.call_later(
                    event.data, self._notify, task_id=f"room_correction_switch_{self.session_id}"
                )
            return
        if (unplayable := self.unplayable_reason) != self._unplayable:
            previous, self._unplayable = self._unplayable, unplayable
            if unplayable is not None:
                # the streams of a group are not this player's alone, and a 5.1 or 7.1 stream
                # plays no correction, so the preview ends
                self.error = unplayable
                self.mass.create_task(self.end_preview())
            elif self.error == previous:
                self.error = None
            self._notify()
        started = (playing := self._player_playing()) and not self._was_playing
        self._was_playing = playing
        if (
            started
            and self._auto_preview
            and self.state == SessionState.RESULT
            and self.preview is None
        ):
            self.mass.create_task(self._preview_selected())

    def _summary(self, key: DesignKey) -> RoomCorrectionSummary:
        """Return the range a design corrects and the runs inside it that it leaves alone."""
        design = self._designs[key]
        return RoomCorrectionSummary(
            corrected_range_hz=design.corrected_range_hz,
            unchanged_ranges_hz=design.unchanged_ranges_hz,
        )

    def _about_room(self, key: DesignKey) -> RoomCorrectionAboutRoom:
        """Return the room before and after a design, its after curves shifted to meet the before curves."""
        assert self._data is not None
        design = self._designs[key]
        return RoomCorrectionAboutRoom(
            freq_hz=self._data.freq_hz,
            channels={
                channel: RoomCorrectionRoomChannel(
                    before_db=channel_data.before_db,
                    after_db=_curve(
                        design.after_db[channel] - design.after_offset_db.get(channel, 0.0)
                    ),
                )
                for channel, channel_data in self._data.channels.items()
            },
        )

    def _key(
        self, variant: RoomCorrectionVariant, overrides: dict[str, bool] | None = None
    ) -> DesignKey:
        """Return a version as designed for the current sound and options, with overrides."""
        return variant, self.sound, replace(self.options, **overrides or {})

    def _design_key(self, variant: RoomCorrectionVariant) -> DesignKey:
        """Return the key a version is designed under for the current sound and options."""
        return _without_virtual_bass(self._key(variant))

    def _level_db(self, key: DesignKey) -> float:
        """Return the loudness of a designed version, the same with and without virtual bass."""
        return self._levels[_without_virtual_bass(key)]

    async def _design(self, key: DesignKey, ahead: bool = False) -> VersionDesign:
        """
        Return a design, designing it when it is not there yet.

        :param key: The design.
        :param ahead: Designed ahead in the background, skipped when it goes stale meanwhile.
        """
        key = _without_virtual_bass(key)
        if (design := self._designs.get(key)) is not None:
            return design
        # held before the task starts
        with nullcontext() if ahead else self._holding(key):
            if (task := self._design_tasks.get(key)) is None:
                task = self.mass.create_task(
                    self._run_design(key), eager_start=False, log_exceptions=False
                )
                self._design_tasks[key] = task
            # a caller that gives up leaves the design to whoever else waits for it
            return await asyncio.shield(task)

    @contextmanager
    def _holding(self, *keys: DesignKey) -> Iterator[None]:
        """Keep designs and their levels while a caller works with them."""
        asked = [_without_virtual_bass(key) for key in keys]
        self._asked.update(asked)
        try:
            yield
        finally:
            for key in asked:
                self._asked[key] -= 1
                if not self._asked[key]:
                    del self._asked[key]

    async def _run_design(self, key: DesignKey) -> VersionDesign:
        """
        Design a version in a worker thread, one design at a time.

        :raises StaleDesign: When nobody wants the design any more by the time it would start.
        """
        variant, sound, options = key

        def _started() -> None:
            if not self._wanted(key):
                raise StaleDesign

        try:
            designs = await self.controller.run_engine(
                partial(
                    self.engine.design_versions,
                    self._room_state,
                    [variant],
                    sound.target(),
                    options,
                ),
                _started,
            )
            self._add_design(key, designs[variant])
        finally:
            self._design_tasks.pop(key, None)
        # an edit session tells about its result once the selected version is designed
        if key == self._design_key(variant) and self.state in RESULT_STATES:
            self._notify()
        return designs[variant]

    def _add_design(self, key: DesignKey, design: VersionDesign) -> None:
        """Keep a design and its loudness."""
        assert self._data is not None
        level = audio_utils.variant_level_db(self._data.freq_hz, design.after_db)
        self._designs[key] = design
        self._levels[key] = level
        if self._loudness_db is not None and level < self._loudness_db:
            self.logger.warning(
                "Version %s of session %s plays %.1f dB below the loudness reference",
                key[0],
                self.session_id,
                self._loudness_db - level,
            )

    def _wanted(self, key: DesignKey) -> bool:
        """
        Return True for a design worth keeping or making.

        That is what a caller waits for, every version for the sound and options the result
        shows or is designed for, the selected version's presets for the latter, and what the
        running preview holds.
        """
        variant, sound, options = key
        target = _without_virtual_bass((variant, *self._target))
        return (
            key in self._asked
            or key in (self._design_key(variant), target)
            or (options == target[2] and variant == self.selected and sound == Sound(sound.preset))
            or (self._preview_key is not None and key == _without_virtual_bass(self._preview_key))
        )

    async def _room(self, options: DesignOptions) -> StoredRoom:
        """Return what a room.json holds, with the all-passes of `options`."""
        assert self._data is not None
        assert self._loudness_db is not None
        # dumped in its turn, so while no design changes the room state
        engine = await self.controller.run_engine(
            partial(self.engine.dump_room, self._room_state, options)
        )
        return StoredRoom(
            mode=self.mode,
            channels=self.channels,
            result=self._data,
            loudness_reference_db=self._loudness_db,
            engine=engine,
        )

    async def _forget_stale(self) -> None:
        """Drop the designs, preview taps and room data that the current design no longer uses."""
        for key in [key for key in self._designs if not self._wanted(key)]:
            del self._designs[key]
            del self._levels[key]
        stale = [key for key in self._preview_stages if key != self._preview_key]
        paths = [stage.ir_path for key in stale if (stage := self._preview_stages.pop(key))]
        await self._delete_files(paths)
        async with self.controller.engine_lock:
            self.engine.forget(self._room_state, self.options)

    def _design_ahead(self) -> None:
        """Design in the background what the user is likely to pick next."""
        # the session may have been saved while the version that plays was designed
        if self.state != SessionState.RESULT:
            return
        if self._background is not None:
            self._background.cancel()
        keys = [self._key(variant) for variant in VARIANTS if self._refusal(variant) is None]
        keys += [
            (self.selected, Sound(RoomCorrectionSoundPreset(preset)), self.options)
            for preset in TARGET_PRESETS
            if self.selected != RoomCorrectionVariant.OFF
        ]
        self._background = self.mass.create_task(self._run_ahead(keys))

    async def _run_ahead(self, keys: list[DesignKey]) -> None:
        """Design versions one after the other, logging a design that fails."""
        for key in keys:
            try:
                await self._design(key, ahead=True)
            except StaleDesign:
                continue
            except ValueError:
                self.logger.exception("Could not design %s ahead", key[0])

    async def _play(self, variant: RoomCorrectionVariant, overrides: dict[str, bool]) -> None:
        """
        Play a version with option overrides.

        :param variant: The version to play.
        :param overrides: The design options that differ from the result's.
        """
        self._require_not_saving()
        self._auto_preview = True
        await self._play_key(self._key(variant, overrides))

    async def _play_key(self, key: DesignKey) -> None:
        """Play a design, handing the playing stream over to it."""
        self._preview_seq += 1
        seq = self._preview_seq
        running = self._preview_key is not None
        self.preview = key[0]
        try:
            selected = [self._key(self.selected)] if key[0] == RoomCorrectionVariant.OFF else []
            items = list(dict.fromkeys([key, *selected]))
            with self._holding(*items):
                for item in items:
                    await self._design(item)
                gain = self._preview_gain(key)
                stage = await self._preview_stage(key)
        except BaseException:
            if seq == self._preview_seq:
                self._auto_preview = False
                if running:
                    await self.end_preview()
                else:
                    self.preview = None
                    self._notify()
            raise
        if seq != self._preview_seq:
            return
        self._preview_key = key
        self.mass.streams.audio.set_room_correction_preview(
            self.player_id, RoomCorrectionPreview(stage, gain, stereo_only=len(self.channels) > 1)
        )
        try:
            await self._follow_switch()
        finally:
            # the preview is set, also when playback failed to follow
            self._notify()

    async def _follow_switch(self) -> None:
        """Let playback follow a changed preview, which shows as switching until it is heard."""
        self._switch_pending = True
        try:
            with lost_command_as_error():
                await self.mass.config.follow_dsp_change(self.player_id)
        except BaseException:
            self._switch_pending = False
            raise

    async def _preview_stage(self, key: DesignKey) -> RoomCorrectionStage | None:
        """Return the stage a design previews with, writing its taps on first use."""
        if key not in self._preview_stages:
            stage = None
            if correction := await self._correction(key):
                taps, sample_rate, delay = correction
                self._preview_files += 1
                path = os.path.join(self.session_dir, f"preview_{self._preview_files}.wav")
                await asyncio.to_thread(os.makedirs, self.session_dir, exist_ok=True)
                try:
                    await asyncio.to_thread(
                        audio_utils.write_wav, path, taps.astype(np.float32), sample_rate
                    )
                except OSError:
                    await self._delete_files([path])
                    raise
                stage = RoomCorrectionStage(
                    path, sample_rate, taps.shape[1], delay, virtual_bass=self._virtual_bass(key)
                )
            self._preview_stages[key] = stage
        return self._preview_stages[key]

    async def _delete_files(self, paths: list[str]) -> None:
        """Delete files of the session, which end with its folder when that fails."""
        for path in paths:
            with suppress(OSError):
                await asyncio.to_thread(os.remove, path)

    def _virtual_bass(self, key: DesignKey) -> VirtualBass | None:
        """Return the virtual bass a version plays with, None when it plays none."""
        if (
            key[0] == RoomCorrectionVariant.OFF
            or not key[2].virtual_bass
            or self._virtual_bass_cutoff_hz is None
        ):
            return None
        return VirtualBass(self._virtual_bass_cutoff_hz)

    async def _correction(self, key: DesignKey) -> tuple[npt.NDArray[np.float64], int, int] | None:
        """Return the taps of a design, their sample rate and their delay in samples."""
        variant = key[0]
        if variant == RoomCorrectionVariant.OFF:
            return None
        design = await self._design(key)
        cross_feed = design.cross_feed
        if design.fir is None:
            sample_rate = cross_feed.sample_rate if cross_feed else ANALYSIS_SAMPLE_RATE
            taps = await asyncio.to_thread(
                audio_utils.peq_taps,
                design.peq_bands,
                design.peq_preamp_db,
                design.peq_channel_gain_db,
                self.channels,
                sample_rate,
            )
            latency_s = 0.0
        else:
            taps, sample_rate = design.fir.taps, design.fir.sample_rate
            latency_s = design.fir.latency_s
        if delays := arrival_delays_s(self._data.centering if self._data else None):
            taps = audio_utils.delayed_taps(
                taps, [delays.get(channel, 0.0) for channel in self.channels], sample_rate
            )
        if cross_feed is not None:
            taps = await asyncio.to_thread(audio_utils.true_stereo_taps, taps, cross_feed.taps)
            latency_s += cross_feed.latency_s
        return taps, sample_rate, round(latency_s * sample_rate)

    def _preview_gain(self, key: DesignKey) -> float:
        """Return the gain a preview plays a design at, Off as loud as the selected version."""
        if key[0] != RoomCorrectionVariant.OFF:
            return self.level_match_gain(key)
        selected = self._key(self.selected)
        loudness = self._level_db(selected) + self.level_match_gain(selected)
        return min(0.0, loudness - self._level_db(key))

    async def _redesign(
        self, new_sound: Sound, new_options: DesignOptions, pick: RoomCorrectionVariant | None
    ) -> None:
        """
        Design the result for another sound setting and design options and show it.

        :param new_sound: The sound setting.
        :param new_options: The design options.
        :param pick: The version to select, None to keep the selected one.
        """

        def _selection() -> RoomCorrectionVariant:
            selected = pick or self.selected
            return selected if self._refusal(selected, new_options) is None else RECOMMENDED_VARIANT

        if self._background is not None:
            self._background.cancel()
        self._design_count += 1
        count = self._design_count
        self._target = (new_sound, new_options)
        try:
            # again for the version a preview selected while the one before it was designed
            while True:
                selected = _selection()
                for variant in dict.fromkeys((RoomCorrectionVariant.OFF, selected)):
                    await self._design((variant, new_sound, new_options))
                if count != self._design_count or selected == _selection():
                    break
        except BaseException:
            if count == self._design_count:
                self._target = (self.sound, self.options)
            raise
        # the session may have ended meanwhile, or been saved
        if count != self._design_count or self.state != SessionState.RESULT:
            return
        self.sound, self.options, self.selected = new_sound, new_options, selected
        # Off stays off, the selected correction is heard once the user goes back to it
        if self.preview is not None:
            keeps = self.preview == RoomCorrectionVariant.OFF or (
                pick is None and self._refusal(self.preview, new_options) is None
            )
            await self._play(self.preview if keeps else selected, {})
        await self._forget_stale()
        self._design_ahead()
        self._notify()

    def _offered_sound(self, sound: Sound, options: DesignOptions) -> Sound:
        """Return the sound with Reference as Neutral, its same curve, while Neutral cannot follow."""
        if sound.preset == RoomCorrectionSoundPreset.REFERENCE and not self.engine.follows_speaker(
            self._room_state, options
        ):
            return replace(sound, preset=RoomCorrectionSoundPreset.NEUTRAL)
        return sound

    def _overrides(self, options: dict[str, bool] | None) -> dict[str, bool]:
        """Return the design options a command gives by name, refusing one it does not know."""
        overrides = _option_overrides(options)
        if options is not None and (unknown := set(options) - set(overrides)):
            raise InvalidDataError(f"Unknown design options: {sorted(unknown)}")
        return overrides

    def _check_choice(self, variant: RoomCorrectionVariant, options: DesignOptions) -> None:
        """Raise when the result does not offer a version with these design options."""
        if variant not in VARIANTS:
            raise api_error(InvalidCommand, ErrorCode.UNKNOWN_VARIANT)
        if refusal := self._refusal(variant, options):
            raise api_error(ActionUnavailable, refusal)
        if options.pair_cancel and (refusal := self._pair_cancel_refusal()):
            raise api_error(ActionUnavailable, refusal)

    def _refusal(
        self, variant: RoomCorrectionVariant, options: DesignOptions | None = None
    ) -> ErrorCode | None:
        """Return why a version cannot be used with the design options, None when it can."""
        assert self._data is not None
        if variant not in PHASE_VARIANTS:
            return None
        if self.mode == RoomCorrectionMode.ROOM:
            # an all-pass only helps near the seat it was designed for, not across a room
            return ErrorCode.ROOM_MODE
        if is_quick(self._data.spots, options or self.options):
            return ErrorCode.QUICK
        if not self._data.phase_usable:
            return ErrorCode.PHASE_UNUSABLE
        return None

    @property
    def _offers_virtual_bass(self) -> bool:
        """Return whether the speakers play virtual bass, which a set with a subwoofer never does."""
        player = self.mass.players.get_player(self.player_id)
        return self._virtual_bass_cutoff_hz is not None and not (
            player and has_subwoofer(player.state.channel_layout)
        )

    def _default_options(self) -> DesignOptions:
        """Return the design options a new result of these speakers starts with."""
        return DesignOptions(virtual_bass=self._offers_virtual_bass)

    def _available_options(self) -> list[str]:
        """Return the design options that can change the design of the result now."""
        assert self._data is not None
        spread = self._data.spots >= SPREAD_MIN_SPOTS
        available: dict[str, bool] = {
            RoomCorrectionOption.FULL_RANGE: not spread,
            RoomCorrectionOption.STRONG_CORRECTION: True,
            RoomCorrectionOption.IGNORE_MIC_LIMITS: True,
            RoomCorrectionOption.RINGING_CORRECTION: bool(self._data.ringing),
            RoomCorrectionOption.DIP_LIFT: spread,
            RoomCorrectionOption.PAIR_CANCEL: self._pair_cancel_refusal() is None,
            RoomCorrectionOption.RESPECT_SPEAKER_BASS: self._data.speaker_bass,
            VIRTUAL_BASS_OPTION: self._offers_virtual_bass,
        }
        return [str(option) for option, shown in available.items() if shown]

    def _pair_cancel_refusal(self) -> ErrorCode | None:
        """Return why the stereo pair cannot cancel modes, None when it can."""
        assert self._data is not None
        # a session that measured one channel finds no pair either
        return None if self._data.pair_cancel else ErrorCode.NO_PAIR_CANCEL

    @property
    def _switching(self) -> bool:
        """Return True until the player plays the last preview switch."""
        return self._switch_pending or asyncio.get_running_loop().time() < self._heard_at

    def _require_not_saving(self) -> None:
        """Raise once a save ended the preview, a preview would outlive the session's files."""
        if self._saving:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)

    def _forget_switch(self) -> None:
        """Stop waiting for the last preview switch to be heard."""
        self._switch_pending = False
        self._heard_at = 0.0
        self.mass.cancel_timer(f"room_correction_switch_{self.session_id}")

    def _stop_following(self) -> None:
        """Stop what runs for a session that goes on: designs ahead, progress, player events."""
        if self._background is not None:
            self._background.cancel()
        if self._ticker is not None:
            self._ticker.cancel()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self._forget_switch()

    def _set_state(self, state: SessionState) -> None:
        """Move to a state, an ended or saved session lets go of the player's DSP."""
        if state in (*ENDED_STATES, SessionState.APPLIED):
            self.release_dsp_live()
        super()._set_state(state)

    def _progress(self) -> RoomCorrectionProgress | None:
        """Return how far the running work is and how long it still takes, None when none runs."""
        if self.state == SessionState.COMPUTING and self._plan:
            measured = self.controller.spot_analysis_seconds is not None
            now = asyncio.get_running_loop().time()
            stage, seconds = self._plan[self._plan_stage]
            stage_done = min(now - self._stage_started, 0.95 * seconds)
            done = sum(seconds for _, seconds in self._plan[: self._plan_stage]) + stage_done
            total = sum(seconds for _, seconds in self._plan)
            return stage_progress(
                stage,
                done / total if total else 0.0,
                total - done if measured else None,
                seconds - stage_done if measured else None,
            )
        return super()._progress()

    def _start_plan(self, plan: list[tuple[RoomCorrectionProgressStage, float]]) -> None:
        """Start a computation of these stages, each with the seconds it is expected to take."""
        self._plan = plan
        self._plan_stage = 0
        self._stage_started = asyncio.get_running_loop().time()

    def _enter_stage(self, stage: RoomCorrectionProgressStage) -> None:
        """Move the computation on to one of its stages."""
        self._plan_stage = next(i for i, (name, _) in enumerate(self._plan) if name == stage)
        self._stage_started = asyncio.get_running_loop().time()
        self._notify()

    def _on_designing(self) -> None:
        """Move the computation on to designing, called from the engine's worker thread."""
        self.mass.loop.call_soon_threadsafe(
            self._enter_stage, RoomCorrectionProgressStage.DESIGNING
        )


def _option_overrides(options: dict[str, bool] | None) -> dict[str, bool]:
    """Return the known design options by name, raising when one is not a bool."""
    if options is None:
        return {}
    if not isinstance(options, dict) or not all(
        isinstance(value, bool) for value in options.values()
    ):
        raise InvalidDataError(f"Invalid design options: {options}")
    names = DesignOptions.names()
    return {key: value for key, value in options.items() if key in names}


def _checked_sound(sound: RoomCorrectionSound) -> Sound:
    """Return a sound setting, raising for one the result does not offer."""
    if sound.preset not in TARGET_PRESETS or not all(
        _is_sound_step(value) for value in (sound.bass_db, sound.treble_db)
    ):
        raise InvalidDataError(f"Invalid sound: {sound.to_dict()}")
    return Sound(sound.preset, sound.bass_db, sound.treble_db)


def _is_sound_step(value: float) -> bool:
    """Return True for a bass or treble gain the sound setting offers."""
    return abs(value) <= SOUND_MAX_DB and float(value / SOUND_STEP_DB).is_integer()


def _eq_band(band: PEQBand) -> ParametricEQBand:
    """Return a band of a design as a profile stores it."""
    return ParametricEQBand(
        frequency=band.frequency,
        q=band.q,
        gain=band.gain,
        type=ParametricEQBandType(band.type),
        channel=AudioChannel(band.channel),
    )


def _curve(values: npt.NDArray[np.float64]) -> list[float]:
    """Return a curve as the result sends it."""
    return [round(float(value), 3) for value in values]
