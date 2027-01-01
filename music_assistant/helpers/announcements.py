"""
Helpers for player providers that mix an announcement into the audio a player plays.

Such a provider plays the clip over the music, which it turns down (ducks) for as long
as the clip lasts. The clip is wrapped in ducked silence: a lead-in in which the music
is already quiet and nothing is said yet, and a tail after it. The announcement volume
is raised in the lead-in and put back in the tail, so neither change is heard on the
music itself.

A group announcement reaches such a provider as one call per member. The members share
one instant through a plan registry the provider keeps, so every room plays the clip
at the same time.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable, Iterable

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player

# Music gain (dB) under the clip while it plays. -18 dB puts the music clearly in the
# background under speech (-12 was field-judged too shallow).
ANNOUNCEMENT_DUCK_DB: Final[int] = -18
# Ducked silence before the clip. The announcement volume is raised inside it, where
# it cannot be heard as the music getting louder. It has to cover the duck's ramp plus
# the round trip of the volume command.
ANNOUNCEMENT_DUCK_LEAD_S: Final[float] = 0.5
# Ducked silence after the clip, so the volume restore lands while the music is still
# ducked: a restore that lands later plays a moment of full-level music at the
# announcement volume.
ANNOUNCEMENT_DUCK_TAIL_S: Final[float] = 1.0
# Where inside the ducked lead-in the announcement volume is raised: past the duck's
# own ramp, with the rest of the lead left for the command to reach the device before
# the announcement itself becomes audible.
ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS: Final[int] = 200
# Pad after the clip's audible end before the pre-announcement volume is restored:
# covers the jitter between the planned instant and true audibility.
ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS: Final[int] = 500


def shared_announcement_instant(
    plans: dict[tuple[str, str], int],
    group_id: str,
    render_key: str,
    now: int,
    plan_instant: Callable[[], int],
) -> int:
    """
    Return the instant the members of a group start one announcement at.

    The first call for an announcement plans the instant and the calls for the other
    members of the group get that same one.

    :param plans: The registry of planned instants the provider keeps.
    :param group_id: Id of the group player whose members announce together.
    :param render_key: Identity of the announcement audio; an instant is only ever
        shared between calls for the same announcement.
    :param now: The current time, on the clock and in the unit of the instants.
    :param plan_instant: Plans the instant for all members of the group.
    """
    # prune settled plans so the registry cannot grow with announcement history
    for key in [key for key, instant in plans.items() if instant <= now]:
        del plans[key]
    plan_key = (group_id, render_key)
    if (instant := plans.get(plan_key)) is None:
        instant = plans[plan_key] = plan_instant()
    return instant


def announcement_volume_levels(
    mass: MusicAssistant, target: Player | None, volume_level: int | None
) -> tuple[int, int] | None:
    """
    Return the device volume a player has before and during an announcement.

    These are the levels its device is really set to, with the volume limits configured
    on the player applied. None when the announcement leaves the volume alone.

    :param mass: The Music Assistant instance.
    :param target: The player the announcement volume is set on, if any.
    :param volume_level: The announcement volume level, if any.
    """
    if volume_level is None or target is None or (prev_volume := target.volume_level) is None:
        return None
    scale = mass.players.scale_volume_to_device
    return scale(target.player_id, prev_volume), scale(target.player_id, volume_level)


async def announcement_volume_around_clip(
    mass: MusicAssistant,
    targets: Iterable[Player],
    volume_level: int,
    bumped: dict[str, int],
    hold_until: Callable[[float], Awaitable[None]],
    raise_at: float,
    restore_at: float,
    logger: logging.Logger,
) -> None:
    """
    Move players to the announcement volume and back, inside the ducked silence of a clip.

    :param mass: The Music Assistant instance.
    :param targets: The players to set the announcement volume on.
    :param volume_level: The announcement volume level.
    :param bumped: Mapping that tracks the level each player still has to be put back
        on. When this call fails or is cancelled, the caller restores what is left in it.
    :param hold_until: Waits for an instant on the clock the clip is timed on.
    :param raise_at: The instant to raise the volume at, on that clock:
        ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS into the lead-in.
    :param restore_at: The instant to put the volume back at, on that clock:
        ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS after the announcement audio ends.
    :param logger: Logs a volume that could not be restored.
    """
    await hold_until(raise_at)
    await apply_announcement_volume(mass, targets, volume_level, bumped)
    await hold_until(restore_at)
    await restore_announcement_volume(mass, bumped, logger)


async def apply_announcement_volume(
    mass: MusicAssistant, targets: Iterable[Player], volume_level: int, bumped: dict[str, int]
) -> None:
    """
    Put players on the announcement volume.

    :param mass: The Music Assistant instance.
    :param targets: The players to set the announcement volume on.
    :param volume_level: The announcement volume level.
    :param bumped: Mapping that is filled in-place with the previous level per player
        id, so the caller restores exactly what was changed even if this call fails.
    """
    changed: list[Player] = []
    for target in targets:
        prev_volume = target.volume_level
        if prev_volume is None or prev_volume == volume_level or target.player_id in bumped:
            continue
        bumped[target.player_id] = prev_volume
        changed.append(target)
    # the command travels through the controller so it lands on the control that owns
    # the output, on that control's own scale
    results = await asyncio.gather(
        *[mass.players.set_volume_instantly(target.player_id, volume_level) for target in changed],
        return_exceptions=True,
    )
    for target, result in zip(changed, results, strict=True):
        if isinstance(result, BaseException):
            target.logger.warning(
                "Could not set the announcement volume on %s: %r", target.name, result
            )


async def restore_announcement_volume(
    mass: MusicAssistant, bumped: dict[str, int], logger: logging.Logger
) -> None:
    """
    Put every bumped player back on the level it had before the announcement.

    An entry is dropped only once its player is restored, so a later call covers
    exactly what this one did not reach.

    :param mass: The Music Assistant instance.
    :param bumped: The level each player carried before the announcement.
    :param logger: Logs a volume that could not be restored.
    """
    for player_id in list(bumped):
        try:
            await mass.players.set_volume_instantly(player_id, bumped[player_id])
        except Exception as err:  # noqa: BLE001 - a failing player must not stop restoring the others
            logger.warning(
                "Could not restore the volume of %s after the announcement: %r", player_id, err
            )
            continue
        del bumped[player_id]
