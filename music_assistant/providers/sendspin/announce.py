"""
Native Sendspin announcement orchestration.

While a Sendspin session plays, an announcement is mixed into its audio: the music is
turned down, the clip plays on top and the music comes back, without the stream being
interrupted (see announce_overlay.py for the mix and playback.py for how the session
replaces the audio it sent ahead). Without playback to mix into, or when the mix turns
out not to be possible once it is asked for, the players controller plays the
announcement its own way.

One mix serves every player of a session, so an announcement is only mixed in when it
is meant for all of them: for a player that plays alone, and for the members of a group
player that announces. A group announcement arrives as one call per member, which names
the group player; the calls share the mix of their session, each sets the volume of its
own player, and sessions that play for one group start the clip at one shared instant.
It is mixed in for all members of the group or for none: the first call finds out
whether every session that plays for the group can take the mix, and when one cannot,
every call hands the announcement back and the group plays it itself.

A client plays audio its output delay before its timestamp and changes its volume when
the command arrives, so a volume command for a client is sent that much before the audio
it is meant for. The music under the clip is turned down further by what the volume
change adds. Both only hold for the volume of the client itself: a volume that goes
through another control is set at the time of the audio, without making up for it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from music_assistant_models.constants import PLAYER_CONTROL_NATIVE, PLAYER_CONTROL_NONE
from music_assistant_models.enums import PlayerFeature
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.helpers.announcements import (
    ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS,
    ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS,
    announcement_volume_levels,
    apply_announcement_volume,
    restore_announcement_volume,
    shared_announcement_instant,
)
from music_assistant.models.player_protocol import NativeAnnouncementUnavailable

from .announce_overlay import AnnouncementOverlay

if TYPE_CHECKING:
    from music_assistant_models.player import PlayerMedia

    from music_assistant.controllers.players.helpers import AnnounceData
    from music_assistant.controllers.streams.announcements import AnnouncementRender

    from .playback import SendspinPlaybackSession
    from .player import SendspinPlayer
    from .provider import SendspinProvider

# Exponent of the volume curve a Sendspin player applies: amplitude = (volume / 100) ^ 1.5.
_VOLUME_CURVE_EXPONENT = 1.5


@dataclass
class SessionAnnouncement:
    """One announcement on a playback session, shared by the players it is played for."""

    # how much louder each of those players plays for it, as amplitude
    volume_gains: list[float] = field(default_factory=list)
    # the calls that play it now
    users: int = 0
    # Places the clip in the session audio. Done once its lead-in was sent, with the
    # server-clock time that starts at.
    placing: asyncio.Task[tuple[AnnouncementOverlay, int]] | None = None
    # it played, or was given up: a call that comes for it now has nothing left to play
    over: bool = False


@dataclass
class GroupAnnouncement:
    """The announcement of a group player, shared by the sessions that play for the group."""

    # the announcement as the group registered it
    announce_data: AnnounceData
    # What the players of each of those sessions share, by the id of the player that
    # leads the session. Empty when not every member of the group can have it mixed in.
    sessions: dict[str, SessionAnnouncement]


async def play_announcement(
    player: SendspinPlayer, announcement: PlayerMedia, volume_level: int | None
) -> None:
    """
    Play an announcement on the player by mixing it into what its session plays.

    Returns once the announcement played, or the playback it is mixed into stopped.

    :param player: The player the announcement targets.
    :param announcement: The announcement to play.
    :param volume_level: Optional volume level for the announcement.
    :raises NativeAnnouncementUnavailable: If the announcement cannot be mixed in (any
        more). Nothing of it was sent to the players then.
    """
    announce_data = cast("AnnounceData | None", announcement.custom_data)
    if not announce_data or "announcement_url" not in announce_data:
        raise PlayerCommandFailed(
            f"Announcement for {player.display_name} carries no announcement data"
        )
    renderer = player.mass.streams.announcement_renderer
    render = renderer.acquire(announce_data)
    try:
        # the clip is mixed in as a whole, and its exact length times the volume changes
        duration = await render.wait_finished()
        if duration is None:
            duration = render.duration
        if duration <= 0:
            player.logger.warning(
                "Announcement for %s produced no audio; nothing to play", player.display_name
            )
            return
        await _announce_over_session(
            player, render, volume_level, announce_data.get("group_player_id")
        )
    finally:
        await renderer.release(render)


def offers_announcement(player: SendspinPlayer) -> bool:
    """
    Return whether the player offers to mix an announcement into what its session plays.

    It does while its session plays, for a player that plays alone and for the members
    of a group player that announces: one mix is heard on every player of a session.
    A bridged player that plays alone leaves it to the protocol it rides on when that
    mixes announcements itself, which starts sooner. Whether the mix can start is only
    known when it is asked for, see play_announcement.

    :param player: The player the announcement targets.
    """
    # The features of the player hold this, and the session reads those while it resolves
    # the channel of a player. So nothing here may resolve a channel itself: not the audio
    # requirements of a role, and nothing of the session but whether it plays.
    if player.player is None:
        return False
    session_players = player.session_players()
    if not session_players or not session_players[0].playback_session.plays_audio:
        return False
    if _announcing_group_id(player) is None and (
        len(session_players) > 1 or _underlying_protocol_announces(player)
    ):
        return False
    # not every bridged player takes a timed clear
    return all(
        role.supports_timestamped_clear()
        for client in player.api.group.clients
        for role in client.roles_by_family("player")
    )


def announcement_session(player: SendspinPlayer) -> SendspinPlaybackSession | None:
    """
    Return the playback session an announcement on the player can be mixed into now.

    None when the player does not offer the mix (see offers_announcement), the audio its
    session sent would keep the announcement waiting too long, or a client of the
    session cannot have the audio it was sent replaced.

    :param player: The player the announcement targets.
    """
    if not offers_announcement(player):
        return None
    session = player.session_players()[0].playback_session
    if not session.can_mix_announcement() or not all(
        role.supports_timestamped_clear()
        for client in player.api.group.clients
        for role in client.active_roles
        if role.get_audio_requirements() is not None
    ):
        return None
    return session


def volume_can_be_set(player: SendspinPlayer) -> bool:
    """
    Return whether the announcement volume can be set on the player.

    :param player: The player the announcement targets.
    """
    target = player.player
    return (
        target is not None
        and target.volume_control != PLAYER_CONTROL_NONE
        and target.volume_level is not None
    )


async def _announce_over_session(
    player: SendspinPlayer,
    render: AnnouncementRender,
    volume_level: int | None,
    group_id: str | None,
) -> None:
    """
    Mix the clip into the session the player plays in and move its volume around it.

    :param player: The player the announcement targets.
    :param render: The (finished) announcement render to play.
    :param volume_level: Optional volume level for the announcement.
    :param group_id: The id of the group player whose announcement the player plays as
        one of its members, None for an announcement on the player itself.
    :raises NativeAnnouncementUnavailable: If the announcement cannot be mixed in (any more).
    """
    provider = cast("SendspinProvider", player.provider)
    session, shared = _session_announcement(player, group_id)
    if shared.over:
        # the call for another player of the session had every player play it
        return
    if not volume_can_be_set(player):
        volume_level = None
    shared.users += 1
    shared.volume_gains.append(_volume_gain(player, volume_level))
    if (placing := shared.placing) is None:
        placing = shared.placing = asyncio.create_task(
            _place_overlay(player, session, render, shared, group_id)
        )
    bumped: dict[str, int] = {}
    try:
        # shielded: the mix serves every player the announcement is played for
        overlay, start_us = await asyncio.shield(placing)
        player.logger.info(
            "Playing an announcement on %s, mixed into its playback", player.display_name
        )
        if volume_level is not None:
            await _volume_around_clip(player, overlay, start_us, volume_level, bumped)
        await overlay.wait_ended(provider.server_api.clock.now_us)
    finally:
        if bumped:
            # A failed or cancelled announcement leaves the music playing, so whatever the
            # timeline above did not put back still has to be restored - from its own
            # task, since an await here is cancelled along with this one.
            player.mass.create_task(restore_announcement_volume(player.mass, bumped, player.logger))
        shared.users -= 1
        if shared.users == 0 and (
            placing.cancelled() or not placing.done() or not placing.exception()
        ):
            # A failed placing stays, so a call that comes later fails like this one.
            shared.over = True
            shared.placing = None
            if not placing.done():
                placing.cancel()
            elif not placing.cancelled():
                session.end_announcement(placing.result()[0])


def _session_announcement(
    player: SendspinPlayer, group_id: str | None
) -> tuple[SendspinPlaybackSession, SessionAnnouncement]:
    """
    Return the session an announcement is mixed into, and what its players share for it.

    The calls for the members of an announcing group come in one by one, also after the
    clip started or ended, and those of one session all get the same one for as long as
    the announcement of the group runs. An announcement on one player shares nothing
    with any other call: the same clip can be asked for again at any time.

    :param player: The player the announcement targets.
    :param group_id: The id of the group player whose announcement it is, if any.
    :raises NativeAnnouncementUnavailable: If the announcement cannot be mixed in.
    """
    if group_id is None:
        session = announcement_session(player)
        if session is None or len(player.session_players()) > 1:
            raise NativeAnnouncementUnavailable(
                "the announcement cannot be mixed into what it plays now"
            )
        return session, SessionAnnouncement()
    # Whether the mix can start was found out for the whole group, by its first call. A
    # call that comes later, also while the clip plays, takes part in what its session
    # has for the announcement.
    sessions = _group_announcement(player, group_id).sessions
    session_players = player.session_players()
    session = session_players[0].playback_session if session_players else None
    if session is None or (shared := sessions.get(session.player.protocol_id)) is None:
        raise NativeAnnouncementUnavailable(
            "not every player of its group can have the announcement mixed into what it plays"
        )
    return session, shared


def _group_announcement(player: SendspinPlayer, group_id: str) -> GroupAnnouncement:
    """
    Return what the sessions that play for an announcing group share for its announcement.

    The first call for the announcement finds out whether every member of the group
    can have it mixed in now. The calls that follow, for any member, go by that.

    :param player: The player the announcement targets.
    :param group_id: The id of the group player that announces.
    """
    renderer = player.mass.streams.announcement_renderer
    announcements = cast("SendspinProvider", player.provider).group_announcements
    # a group that ended, or started another, announcement
    for key in [
        key
        for key, announcement in announcements.items()
        if renderer.get_for_player(key) is not announcement.announce_data
    ]:
        del announcements[key]
    if (group := announcements.get(group_id)) is None:
        member_sessions = _member_sessions(player, group_id)
        group = announcements[group_id] = GroupAnnouncement(
            cast("AnnounceData", renderer.get_for_player(group_id)),
            # for all members or for none: a group that plays it itself plays it in step
            {
                session.player.protocol_id: SessionAnnouncement()
                for sessions in member_sessions
                for session in sessions
            }
            if all(member_sessions)
            else {},
        )
    return group


def _member_sessions(player: SendspinPlayer, group_id: str) -> list[list[SendspinPlaybackSession]]:
    """
    Return, for each member of a group player, the sessions an announcement can be mixed into.

    Only a session that plays for members of the group alone: its mix is heard on every
    player it plays for.

    :param player: A Sendspin player of one of the members.
    :param group_id: The id of the group player.
    """
    from .player import SendspinPlayer  # noqa: PLC0415 - player.py imports this module

    group_player = player.mass.players.get_player(group_id)
    members = list(player.mass.players.iter_group_members(group_player)) if group_player else []
    member_ids = {member.player_id for member in members}
    return [
        [
            session
            for protocol in member.attached_protocols.values()
            if isinstance(protocol, SendspinPlayer)
            and (session := announcement_session(protocol)) is not None
            and all(
                (heard_on := session_player.player) is not None and heard_on.player_id in member_ids
                for session_player in protocol.session_players()
            )
        ]
        for member in members
    ]


async def _place_overlay(
    player: SendspinPlayer,
    session: SendspinPlaybackSession,
    render: AnnouncementRender,
    shared: SessionAnnouncement,
    group_id: str | None,
) -> tuple[AnnouncementOverlay, int]:
    """
    Have the session mix the clip into its audio, up to where its lead-in was sent.

    :param player: The player whose announcement call came first.
    :param session: The session the clip is mixed into.
    :param render: The (finished) announcement render to play.
    :param shared: The announcement as the players of the session share it.
    :param group_id: The id of the group player whose announcement it is, if any.
    :return: The clip in the session audio and the server-clock time its lead-in starts at.
    :raises NativeAnnouncementUnavailable: If the session cannot mix the clip in (any more).
    """
    pcm_format = session.pcm_format
    clip = b"".join([chunk async for chunk in render.get_stream(pcm_format)])
    # The volume gains are read only now, when every call that came with this one has
    # registered its player. A call that comes later leaves the mix as it is.
    overlay = AnnouncementOverlay(clip, pcm_format, shared.volume_gains)
    # after the clip was rendered, which must not eat into the lead of the shared instant
    overlay.not_before_us = _shared_instant_us(player, group_id, render.key)
    if not session.mix_announcement(overlay):
        raise NativeAnnouncementUnavailable(
            "its playback ended, changed its audio format or plays another announcement"
        )
    try:
        start_us = await overlay.wait_started()
    except asyncio.CancelledError:
        # no call waits for it any more
        session.end_announcement(overlay)
        raise
    if start_us is None:
        raise NativeAnnouncementUnavailable("its playback ended before the announcement started")
    return overlay, start_us


def _shared_instant_us(player: SendspinPlayer, group_id: str | None, render_key: str) -> int | None:
    """
    Return the server-clock time the sessions of an announcing group start the clip at.

    None for an announcement that is not that of a group.

    :param player: The player the announcement targets.
    :param group_id: The id of the group player whose announcement it is, if any.
    :param render_key: Identity of the announcement audio.
    """
    if group_id is None:
        return None
    provider = cast("SendspinProvider", player.provider)

    def plan_instant() -> int:
        # the instant has to suit every session that plays for the group
        return max(
            (
                earliest_us
                for sessions in _member_sessions(player, group_id)
                for session in sessions
                if (earliest_us := session.earliest_announcement_us()) is not None
            ),
            default=0,
        )

    return shared_announcement_instant(
        provider.announce_plans,
        group_id,
        render_key,
        provider.server_api.clock.now_us(),
        plan_instant,
    )


def _announcing_group_id(player: SendspinPlayer) -> str | None:
    """
    Return the id of the group player that holds the player, when that group announces.

    :param player: The player to look up.
    """
    target = player.player
    if target is None or (group_id := target.active_group) is None:
        return None
    if player.mass.streams.announcement_renderer.get_for_player(group_id) is None:
        return None
    return group_id


def _underlying_protocol_announces(player: SendspinPlayer) -> bool:
    """
    Return whether the player is bridged over a protocol that plays announcements itself.

    :param player: The player to look up.
    """
    target = player.player
    if target is None or (underlying_id := player.underlying_protocol_id) is None:
        return False
    underlying = target.attached_protocols.get(underlying_id)
    return (
        underlying is not None and PlayerFeature.PLAY_ANNOUNCEMENT in underlying.supported_features
    )


def _volume_gain(player: SendspinPlayer, volume_level: int | None) -> float:
    """
    Return the amplitude the player's audio is multiplied by at the announcement volume.

    :param player: The player the announcement targets.
    :param volume_level: The announcement volume level, None when the volume stays.
    """
    if not _volume_is_of_client(player):
        # the curve of another control is not known, so nothing is made up for
        return 1.0
    levels = announcement_volume_levels(player.mass, player.player, volume_level)
    if levels is None:
        return 1.0
    prev_level, announce_level = levels
    if prev_level <= 0:
        # silent before, so the music stays silent under the clip
        return float("inf") if announce_level > 0 else 1.0
    return float((announce_level / prev_level) ** _VOLUME_CURVE_EXPONENT)


def _volume_is_of_client(player: SendspinPlayer) -> bool:
    """
    Return whether the volume of the player is that of its Sendspin client.

    :param player: The player the announcement targets.
    """
    if (target := player.player) is None:
        return False
    volume_control = target.volume_control_for_output(player.protocol_id)
    if volume_control == PLAYER_CONTROL_NATIVE:
        return target.own_protocol is player
    return bool(volume_control == player.protocol_id)


async def _volume_around_clip(
    player: SendspinPlayer,
    overlay: AnnouncementOverlay,
    start_us: int,
    volume_level: int,
    bumped: dict[str, int],
) -> None:
    """
    Move the volume of the player to the announcement level and back.

    Returns early when the audio the announcement plays over stops.

    :param player: The player the announcement targets.
    :param overlay: The announcement in the session audio.
    :param start_us: The server-clock time the lead-in of the clip starts at.
    :param volume_level: The announcement volume level.
    :param bumped: Mapping that tracks which players still need restoring.
    """
    assert player.player is not None  # guaranteed by volume_can_be_set
    provider = cast("SendspinProvider", player.provider)
    now_us = provider.server_api.clock.now_us
    # a client plays this much before its timestamps, and changes its volume on arrival
    early_us = player.output_delay_us if _volume_is_of_client(player) else 0
    if not await overlay.wait_until(
        start_us + ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS * 1000 - early_us, now_us
    ):
        return
    await apply_announcement_volume(player.mass, [player.player], volume_level, bumped)
    # put back after the clip as it was sent: a source that stalls moves its end
    if (clip_end_us := await overlay.wait_clip_ended()) is None or not await overlay.wait_until(
        clip_end_us + ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS * 1000 - early_us, now_us
    ):
        return
    await restore_announcement_volume(player.mass, bumped, player.logger)
