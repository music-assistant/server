"""The DSP loudness filter, which follows each player's volume while its streams play."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.dsp import LoudnessFilter
from music_assistant_models.enums import EventType

from music_assistant.helpers.dsp import get_dsp_filter
from music_assistant.helpers.dsp_loudness import (
    LOUDNESS_DEFAULT_REFERENCE,
    is_loudness_on,
    loudness_bass_db,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.dsp import DSPConfig
    from music_assistant_models.event import MassEvent

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player

# a volume slider drag ends before the stream follows it
LOUDNESS_SETTLE_SECONDS: Final = 0.4
# a smaller change of the boost is not worth a handover
LOUDNESS_STEP_DB: Final = 0.5


class PlayerDspLoudness:
    """Keeps the bass boost each player's loudness filter plays and moves streams to a new one."""

    def __init__(self, mass: MusicAssistant) -> None:
        """
        Initialize the loudness of the players.

        :param mass: The Music Assistant instance.
        """
        self.mass = mass
        # the boost each player's new chains play, with the reference volume it is for
        self._bass: dict[str, tuple[int, float]] = {}
        # the boost a running handover moves each player's streams to
        self._handing_over: dict[str, tuple[int, float]] = {}
        # the players whose loudness played, whose volume changes are followed
        self._followed: set[str] = set()
        self._unsubs: list[Callable[[], None]] = []

    def setup(self) -> None:
        """Follow the volume changes of the players."""
        self._unsubs += [
            self.mass.players.subscribe_player_state_update(self._on_player_update),
            self.mass.subscribe(self._on_player_removed, EventType.PLAYER_REMOVED),
        ]

    def close(self) -> None:
        """Stop following the volume changes of the players."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    def bass_db(self, player_id: str, dsp: DSPConfig) -> float | None:
        """
        Return the bass boost a player's loudness plays, None when its volume is unknown.

        It follows the volume in steps once the volume settles, so all streams of the player
        play the same boost.

        :param player_id: The player whose DSP config it is.
        :param dsp: The DSP config the player streams with.
        """
        if (volume := self._volume(player_id)) is None:
            return None
        reference = _reference_volume(dsp)
        if (held := self._bass.get(player_id)) is not None and held[0] == reference:
            return held[1]
        bass = loudness_bass_db(volume, reference)
        self._bass[player_id] = (reference, bass)
        self._followed.add(player_id)
        return bass

    def _on_player_update(self, player: Player, changed_values: dict[str, tuple[Any, Any]]) -> None:
        """Follow the volume of a player that plays loudness once it settles."""
        if "volume_level" not in changed_values or player.player_id not in self._followed:
            return
        if not is_loudness_on(self.mass.config.get_player_dsp_config(player.player_id)):
            self._forget(player.player_id)
            return
        self.mass.call_later(
            LOUDNESS_SETTLE_SECONDS,
            self._follow_volume,
            player.player_id,
            task_id=f"dsp_loudness_{player.player_id}",
        )

    async def _follow_volume(self, player_id: str) -> None:
        """Move the player's playing streams to the boost of its volume, when it changed enough."""
        dsp = self.mass.config.get_player_dsp_config(player_id)
        if not is_loudness_on(dsp) or (volume := self._volume(player_id)) is None:
            self._forget(player_id)
            return
        reference = _reference_volume(dsp)
        bass = loudness_bass_db(volume, reference)
        held = self._bass.get(player_id)
        if (
            player_id not in self._handing_over
            and held is not None
            and held[0] == reference
            and abs(bass - held[1]) < LOUDNESS_STEP_DB
        ):
            return
        # the streams' plans read the new boost during the handover
        target = self._bass[player_id] = self._handing_over[player_id] = (reference, bass)
        heard_at: float | None = None
        try:
            heard_at = await self.mass.streams.audio.hand_over_dsp(player_id, heard_late=True)
        finally:
            if self._handing_over.get(player_id) is target:
                del self._handing_over[player_id]
            # a save or a newer settle may have replaced the boost meanwhile
            if heard_at is None and self._bass.get(player_id) is target:
                # the boost is worked out again at the next settle or stream start
                del self._bass[player_id]

    def _on_player_removed(self, event: MassEvent) -> None:
        """Drop what is kept for a removed player."""
        if event.object_id is not None:
            self._forget(event.object_id)

    def _forget(self, player_id: str) -> None:
        """Stop following a player's volume, its boost is worked out again once loudness plays."""
        self._followed.discard(player_id)
        self._bass.pop(player_id, None)
        self.mass.cancel_timer(f"dsp_loudness_{player_id}")

    def _volume(self, player_id: str) -> int | None:
        """Return a player's volume, None when it is unknown."""
        player = self.mass.players.get_player(player_id)
        return player.state.volume_level if player else None


def _reference_volume(dsp: DSPConfig) -> int:
    """Return the volume a player's loudness plays without a boost."""
    loudness = get_dsp_filter(dsp, LoudnessFilter)
    return (loudness and loudness.reference_volume) or LOUDNESS_DEFAULT_REFERENCE
