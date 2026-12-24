"""The blind comparison of a room correction result: two sounds that play under labels."""

from __future__ import annotations

import asyncio
import os
import secrets
from contextlib import suppress
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import numpy as np
from music_assistant_models.enums import EventType
from music_assistant_models.errors import InvalidCommand, InvalidDataError
from music_assistant_models.room_correction import RoomCorrectionVariant

from music_assistant.constants import ROOM_CORRECTION_BLIND_EVENT_ID
from music_assistant.helpers.dsp import RoomCorrectionPreview, RoomCorrectionStage

from . import audio_utils
from .blind import (
    ANSWERS,
    BLIND_ERRORS,
    BLIND_HEARD_WAIT_SECONDS,
    BLIND_MIN_LISTEN_SECONDS,
    BLIND_TRIALS,
    LABELS,
    BlindBlock,
    build_trials,
)
from .constants import RESULT_STATES, TRANSLATION_OWNER, ErrorCode, api_error
from .result import Result

if TYPE_CHECKING:
    from music_assistant_models.event import MassEvent

    from .engine import DesignOptions
    from .result import DesignKey, Sound


class BlindCompare(Result):
    """The blind block of a session's result: two of its sounds compared under labels."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the session without a blind block."""
        super().__init__(*args, **kwargs)
        # the blind block that runs, or was stopped and shows its result, with its two designs
        self._blind: BlindBlock | None = None
        self._blind_keys: list[DesignKey] = []
        self._blind_gains: dict[DesignKey, float] = {}
        # per design of the block two files with the same taps, and the file that plays: a label
        # switch plays the other one, so the stream hands over also when the sound stays
        self._blind_stages: dict[DesignKey, list[RoomCorrectionStage]] = {}
        self._blind_playing: str | None = None
        # the queue session whose stream last took label switches while it played
        self._blind_live_session: str | None = None
        self._blind_files: list[str] = []
        # the files of dropped blocks, deleted once nothing of a block plays on the player
        self._blind_retired: list[str] = []
        # counts the starts, so one that is prepared late leaves a newer one alone
        self._blind_starts = 0
        # counts the previews and stops the user asked for, not what plays by itself
        self._preview_choices = 0
        # the label of the blind block whose switch the player has not told as heard yet
        self._pending_label: str | None = None
        # one label switch at a time, each done once the player told when it is heard
        self._label_lock = asyncio.Lock()
        self._label_heard = asyncio.Event()

    def blind_state(self) -> dict[str, Any] | None:
        """Return the blind block as clients get it, None without one."""
        if self._blind is None:
            return None
        return self._blind.to_dict() | {
            # a label shows from its switch on, its listening time counts once it is heard
            "playing_label": self._pending_label or self._blind.playing_label,
            "switching": self._switching,
            "can_answer": self._can_answer(),
        }

    async def start_blind(self, sounds: Any) -> None:
        """
        Start a blind block that compares two sounds, in place of a block or preview that runs.

        Label 1 of the first trial plays once both sounds are designed. Playback restarts at
        most once, before that, and both sounds play equally loud.

        :param sounds: The two sounds, each {"variant": str, "options": dict | None} with the
            design options that differ from the result's.
        """
        self._require_state(RESULT_STATES)
        self._require_playable()
        if (
            not isinstance(sounds, list)
            or len(sounds) != len(LABELS)
            or not all(
                isinstance(sound, dict)
                and set(sound) <= {"variant", "options"}
                and isinstance(sound.get("variant"), str)
                for sound in sounds
            )
        ):
            raise InvalidDataError(f"Invalid blind sounds: {sounds}")
        keys = []
        options = []
        for sound in sounds:
            variant = RoomCorrectionVariant(sound["variant"])
            overrides = self._overrides(sound.get("options"))
            key = self._key(variant, overrides)
            self._check_choice(variant, key[2])
            if variant == RoomCorrectionVariant.OFF:
                raise api_error(InvalidCommand, ErrorCode.UNKNOWN_VARIANT)
            keys.append(key)
            options.append(overrides)
        if keys[0] == keys[1]:
            raise InvalidDataError(f"Invalid blind sounds: {sounds}")
        self._blind_starts += 1
        asked = (self._blind_starts, self._preview_choices, (self.sound, self.options))
        stages: dict[DesignKey, list[RoomCorrectionStage]] = {}
        try:
            # a sound that is being designed would replace the block once it is ready
            self._require_unchanged(asked)
            # a design change that ends meanwhile would drop the levels of the sounds
            with self._holding(*keys):
                for key in keys:
                    await self._design(key)
                for key in keys:
                    stages[key] = []
                    for _ in LABELS:
                        stages[key].append(await self._blind_stage(key))
                self._require_playable()
                self._require_unchanged(asked)
                # both play as loud as the quieter of the two would once saved
                loudness = min(self._level_db(key) + self.level_match_gain(key) for key in keys)
                gains = {key: loudness - self._level_db(key) for key in keys}
        except BaseException:
            self._retire(stages)
            raise
        preference, identical = BLIND_TRIALS
        self._drop_block()
        self._blind = block = BlindBlock(
            block_id=secrets.token_hex(8),
            sounds=[
                {"variant": key[0], "options": overrides}
                for key, overrides in zip(keys, options, strict=True)
            ],
            trials=build_trials(preference, identical, secrets.SystemRandom()),
            min_listen_s=BLIND_MIN_LISTEN_SECONDS,
        )
        self._blind_keys, self._blind_gains, self._blind_stages = keys, gains, stages
        self._blind_live_session = None
        try:
            await self._play_label(LABELS[0])
        except BaseException:
            # what took the place of the block meanwhile chose what plays now
            if self._blind is not block:
                raise
            self._drop_block()
            # a block that never played leaves no sound of it on the player, whose error counts
            try:
                await self.end_preview()
            except Exception:
                self.logger.exception(
                    "Could not end the preview of session %s after its blind comparison failed, "
                    "the player may still play it",
                    self.session_id,
                )
            raise
        # the files of a block before this one play no more
        await self._delete_retired()

    async def play_blind(self, label: str) -> None:
        """
        Switch the running blind trial to one of its labels, without a restart.

        :param label: "1" or "2".
        """
        self._running_block()
        if label not in LABELS:
            raise InvalidDataError(f"Invalid blind label: {label}")
        await self._play_label(label)

    async def answer_blind(self, answer: str) -> None:
        """
        Answer the running blind trial and play label 1 of the next, or end the block.

        :param answer: "1", "2" or "same".
        :raises InvalidCommand: Before each label played long enough after its switch, or while the
            player cannot switch to the next trial. The trial then still waits for its answer.
        """
        block = self._running_block()
        if answer not in ANSWERS:
            raise InvalidDataError(f"Invalid blind answer: {answer}")
        if not self._can_answer():
            raise _blind_error("listen_longer")
        if block.index + 1 == len(block.trials):
            block.answer(answer)
            await self._end_block(block)
            return
        await self._play_label(LABELS[0], answer)

    async def stop_blind(self) -> None:
        """Stop the blind block, show its result and preview the selected version again."""
        if self._blind is None or self._blind.result is not None:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        self._preview_choices += 1
        await self._end_block(self._blind)

    async def set_preview(
        self,
        variant: RoomCorrectionVariant | None,
        options: dict[str, bool] | None = None,
    ) -> None:
        """
        Let the player play a version or end the preview, either of which ends a blind block.

        :param variant: The version, None to end the preview.
        :param options: Design options that differ from the result's for this preview only.
        """
        if variant is not None:
            # a preview that is refused leaves the block running
            self._require_state(RESULT_STATES)
            self._require_playable()
            self._check_choice(variant, replace(self.options, **self._overrides(options)))
            self._drop_block()
        self._preview_choices += 1
        await super().set_preview(variant, options)

    async def end_preview(self, follow: bool = True) -> None:
        """
        Return the player to its stored room correction, which ends a blind block.

        :param follow: Let playback follow at once (off when a save follows, which does).
        """
        self._drop_block()
        try:
            await super().end_preview(follow)
        finally:
            await self._delete_retired()

    async def remove_previews(self) -> None:
        """Delete the taps written for previews and blind blocks and stop designing."""
        paths, self._blind_files = self._blind_files, []
        self._blind_retired = []
        await super().remove_previews()
        await self._delete_files(paths)

    async def _play_label(self, label: str, answer: str | None = None) -> None:
        """
        Play a label of the running blind trial, whose listening time counts once it is heard.

        Every label switch hands the stream over to another taps file, also when the sound
        stays, so the player's events and its delay never tell whether the sound changed.

        :param label: "1" or "2".
        :param answer: The answer to the running trial, to play the label of the next one. It
            counts only once the player can switch.
        """
        async with self._label_lock:
            self._require_not_saving()
            block = self._running_block()
            if (refusal := self._switch_refusal()) is not None:
                if refusal == "restarting_player":
                    self._drop_block()
                    await self.end_preview()
                raise _blind_error(refusal)
            if self._blind is not block:
                raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
            if answer is not None:
                # a switch that was asked for first ran since this answer was sent
                if not self._can_answer():
                    raise _blind_error("listen_longer")
                block.answer(answer)
            key = self._blind_keys[block.sound(label)]
            stage = next(s for s in self._blind_stages[key] if s.ir_path != self._blind_playing)
            self._preview_seq += 1
            self.preview = RoomCorrectionVariant.UNKNOWN
            self._preview_key = key
            self._pending_label = label
            self._blind_playing = stage.ir_path
            self._label_heard.clear()
            self.mass.streams.audio.set_room_correction_preview(
                self.player_id,
                RoomCorrectionPreview(
                    stage, self._blind_gains[key], stereo_only=len(self.channels) > 1
                ),
            )
            try:
                await self._follow_switch()
                # the next switch starts once this one was told as heard, never credited with it
                with suppress(TimeoutError):
                    async with asyncio.timeout(BLIND_HEARD_WAIT_SECONDS):
                        await self._label_heard.wait()
            except BaseException:
                if self._pending_label == label:
                    self._pending_label = None
                raise
        self._notify()

    def _switch_refusal(self) -> str | None:
        """Return the code of the error that keeps a label from playing now, None without one."""
        # the first label may restart a stream that began before the session, no later one
        if not self._player_playing() or self._blind_playing is None or self._has_live_stage():
            return None
        dsp_config_id = self.mass.config.get_player_dsp_config_id(self.player_id)
        session = self._queue_session()
        if (
            session is None
            or session != self._blind_live_session
            or self.mass.streams.audio.plays_without_stage(dsp_config_id)
        ):
            return "restarting_player"
        # the player has all of its track and did not ask for the next one yet
        return "between_tracks"

    def _has_live_stage(self) -> bool:
        """Return whether a stream takes a label switch now, noting the queue session it plays."""
        dsp_config_id = self.mass.config.get_player_dsp_config_id(self.player_id)
        if not self.mass.streams.audio.has_live_dsp_stage(dsp_config_id):
            return False
        self._blind_live_session = self._queue_session()
        return True

    def _queue_session(self) -> str | None:
        """Return the session of the queue that plays on the player, None when it is no queue."""
        queues = self.mass.player_queues
        queue = queues.get_active_queue(self.player_id)
        queue_data = queues.queue_data_or_none(queue.queue_id) if queue else None
        return queue_data.session_id if queue_data else None

    async def _blind_stage(self, key: DesignKey) -> RoomCorrectionStage:
        """Write the taps of a design to a new file and return the stage that plays it."""
        correction = await self._correction(key)
        assert correction is not None
        taps, sample_rate, delay = correction
        self._preview_files += 1
        path = os.path.join(self.session_dir, f"preview_{self._preview_files}.wav")
        self._blind_files.append(path)
        await asyncio.to_thread(os.makedirs, self.session_dir, exist_ok=True)
        await asyncio.to_thread(audio_utils.write_wav, path, taps.astype(np.float32), sample_rate)
        return RoomCorrectionStage(
            path, sample_rate, taps.shape[1], delay, virtual_bass=self._virtual_bass(key)
        )

    def _can_answer(self) -> bool:
        """Return True when `blind/answer` takes an answer now."""
        block = self._blind
        return (
            block is not None
            and block.running
            and self._pending_label is None
            and not self._switching
            and (listened_at := block.listened_at()) is not None
            and asyncio.get_running_loop().time() >= listened_at
        )

    async def _end_block(self, block: BlindBlock) -> None:
        """Show the result of a blind block and preview the selected version with its options."""
        block.stop()
        self._pending_label = None
        self._blind_playing = None
        await self._play(self.selected, {})

    def _running_block(self) -> BlindBlock:
        """Return the blind block that waits for answers, raising when none does."""
        if self._blind is None or not self._blind.running:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        return self._blind

    async def _stop(self, resume_music: bool) -> None:
        """
        Stop whatever runs, also a blind block that is still prepared.

        :param resume_music: Also resume the music that measuring stopped.
        """
        # refuses the start that waits, which would play once the preview has ended
        self._blind_starts += 1
        await super()._stop(resume_music)

    def _drop_block(self) -> None:
        """End the blind block, the sound that plays shown as it is."""
        if self._blind is None:
            return
        if self.preview == RoomCorrectionVariant.UNKNOWN:
            playing = self._preview_key
            index = self._blind_keys.index(playing) if playing in self._blind_keys else 0
            self.preview = self._blind.sounds[index]["variant"]
        self._blind = None
        self._retire(self._blind_stages)
        self._blind_keys, self._blind_gains, self._blind_stages = [], {}, {}
        self._blind_playing = None
        self._pending_label = None
        # a label switch that is still on its way to the player is no longer shown
        self._preview_seq += 1
        self._label_heard.set()
        self._notify_blind()

    def _require_unchanged(self, asked: tuple[int, int, tuple[Sound, DesignOptions]]) -> None:
        """
        Raise when the user chose something newer than a blind block that starts.

        :param asked: The number of the start, of the previews the user chose and the design by then.
        """
        design = (self.sound, self.options)
        if (
            asked != (self._blind_starts, self._preview_choices, design)
            or design != self._target
            or self.state not in RESULT_STATES
        ):
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)

    def _retire(self, blind_stages: dict[DesignKey, list[RoomCorrectionStage]]) -> None:
        """Have the taps of a blind block deleted once nothing of a block plays on the player."""
        self._blind_retired += [
            stage.ir_path for stages in blind_stages.values() for stage in stages
        ]

    async def _delete_retired(self) -> None:
        """Delete the taps of dropped blocks, of which nothing plays on the player any more."""
        paths, self._blind_retired = self._blind_retired, []
        for path in paths:
            if path in self._blind_files:
                self._blind_files.remove(path)
                await self._delete_files([path])

    def _notify_blind(self) -> None:
        """Send the blind block to event subscribers, and again once it can be answered."""
        self.mass.signal_event(
            EventType.PROVIDER_EVENT,
            object_id=ROOM_CORRECTION_BLIND_EVENT_ID,
            data={
                "session_id": self.session_id,
                "player_id": self.player_id,
                "blind": self.blind_state(),
            },
        )
        task_id = f"room_correction_blind_{self.session_id}"
        block = self._blind
        now = asyncio.get_running_loop().time()
        # a label switch sends the block when it is asked for and again once it is heard
        if (
            block is None
            or not block.running
            or self._pending_label is not None
            or (listened_at := block.listened_at()) is None
            or listened_at <= now
        ):
            self.mass.cancel_timer(task_id)
            return
        self.mass.call_later(listened_at - now, self._notify_blind, task_id=task_id)

    def _on_player_event(self, event: MassEvent) -> None:
        """Follow the player for the blind block: a heard label, what it can play, playback."""
        applied = event.event == EventType.PLAYER_DSP_APPLIED
        heard = applied and self._switch_pending
        was_playing = self._was_playing
        if not applied and self._unplayable is None and self.unplayable_reason is not None:
            self._drop_block()
        super()._on_player_event(event)
        if heard:
            label, self._pending_label = self._pending_label, None
            if self._blind is not None and label is not None:
                self._blind.play(label, self._heard_at, self._player_playing())
                self._notify_blind()
            self._label_heard.set()
        elif self._was_playing != was_playing and self._blind is not None and self._blind.running:
            # a label is listened to only while the player plays
            self._blind.set_audible(self._was_playing, asyncio.get_running_loop().time())
            self._notify_blind()
        if self._blind is not None and self._blind.running:
            self._has_live_stage()

    async def _redesign(
        self, new_sound: Sound, new_options: DesignOptions, pick: RoomCorrectionVariant | None
    ) -> None:
        """
        Design the result for another sound setting and design options, which ends a blind block.

        :param new_sound: The sound setting.
        :param new_options: The design options.
        :param pick: The version to select, None to keep the selected one.
        """
        self._drop_block()
        await super()._redesign(new_sound, new_options, pick)

    def _notify(self) -> None:
        """Send the session, and its blind block when it has one."""
        super()._notify()
        if self._blind is not None:
            self._notify_blind()


def _blind_error(code: str) -> InvalidCommand:
    """Return a translated error of a blind command with its code in its data."""
    return InvalidCommand(
        BLIND_ERRORS[code],
        translation_key=code,
        translation_owner=TRANSLATION_OWNER,
        data={"code": code},
    )
