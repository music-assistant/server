"""Model/base for a Player Provider implementation."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, ClassVar, Final, final

from music_assistant_models.enums import ProviderFeature
from music_assistant_models.errors import PlayerUnavailableError

from .provider import Provider

if TYPE_CHECKING:
    from music_assistant_models.enums import ChannelLayout, SpeakerChannel

    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol

# the rank of a protocol whose provider declares no protocol_priority
DEFAULT_PROTOCOL_PRIORITY: Final[int] = 100


class PlayerProvider(Provider):
    """
    Base representation of a Player Provider.

    A player provider owns protocols (PlayerProtocol), not players: it registers one per
    device it reaches with the players controller, which owns the player of that device.
    Player Provider implementations should inherit from this base model.
    """

    # the rank of this provider among the output protocols of a player (lower is preferred).
    # A provider without one ranks at DEFAULT_PROTOCOL_PRIORITY, and its own protocol only
    # counts as an output of the player when it plays media itself.
    protocol_priority: ClassVar[int | None] = None

    @property
    @final
    def supported_features(self) -> set[ProviderFeature]:
        """Return the features supported by this Provider."""
        # every player can be removed, which the players controller handles itself
        return {*self._supported_features, ProviderFeature.REMOVE_PLAYER}

    def get_protocol(
        self, protocol_id: str, raise_unavailable: bool = False
    ) -> PlayerProtocol | None:
        """
        Return the protocol object with the given id.

        Only pass ids of this provider's own protocol objects.

        :param protocol_id: ID of one of this provider's protocol objects.
        :param raise_unavailable: Raise if the protocol object is unknown, unavailable or disabled.
        :raises PlayerUnavailableError: If raise_unavailable is set and the protocol object is
            unknown, unavailable or disabled.
        """
        protocol = self.mass.players.get_protocol(protocol_id)
        if (
            protocol is not None
            # a mocked provider (tests) is no owner to compare against
            and isinstance(protocol.provider, PlayerProvider)
            and protocol.provider is not self
        ):
            # still returned: the warning only surfaces callers passing another provider's id,
            # so it names the call site
            caller = frame.f_back if (frame := inspect.currentframe()) else None
            self.logger.warning(
                "Provider %s looked up %s, which belongs to provider %s (called from %s:%s)",
                self.instance_id,
                protocol_id,
                protocol.provider.instance_id,
                caller.f_globals.get("__name__") if caller else "?",
                caller.f_lineno if caller else "?",
            )
            del frame, caller
        if raise_unavailable and (protocol is None or not protocol.available_for_playback):
            msg = f"Player {protocol_id} is not available"
            raise PlayerUnavailableError(msg)
        return protocol

    def schedule_discovery(self) -> None:
        """Run the discovery of this provider in a few seconds; repeated requests run it once."""
        task_id = f"discover_players_{self.instance_id}"
        self.mass.call_later(5, self.mass.run_provider_discovery, self.instance_id, task_id=task_id)

    async def create_group_player(
        self, name: str, members: list[str], dynamic: bool = True
    ) -> Player:
        """
        Create new Group Player.

        Only called for providers that support CREATE_GROUP_PLAYER feature.

        :param name: Name of the group player
        :param members: List of player ids to add to the group
        :param dynamic: Whether the group is dynamic (members can change)
        """
        raise NotImplementedError

    async def create_multi_channel_player(
        self, name: str, speakers: dict[str, tuple[SpeakerChannel, ...]]
    ) -> Player:
        """
        Combine speakers into one new multi-channel player.

        Only called for providers that support the CREATE_MULTI_CHANNEL_PLAYER feature.

        :param name: Name of the new player.
        :param speakers: The channels each speaker plays, in the order of its stream, by the id
            of this provider's protocol of that speaker.
        """
        raise NotImplementedError

    async def add_multi_channel_speakers(
        self, protocol_id: str, speakers: dict[str, tuple[SpeakerChannel, ...]]
    ) -> None:
        """
        Add speakers to a multi-channel player of this provider, each on channels of its own.

        The speakers are added together or not at all. Only called for providers that support
        the CREATE_MULTI_CHANNEL_PLAYER feature.

        :param protocol_id: Id of this provider's protocol of the multi-channel player.
        :param speakers: The channels each speaker plays, in the order of its stream, by the id
            of this provider's protocol of that speaker.
        """
        raise NotImplementedError

    async def remove_multi_channel_speakers(
        self, protocol_id: str, numbers: tuple[int, ...]
    ) -> None:
        """
        Remove speakers from a multi-channel player of this provider.

        The speakers are removed together or not at all. Only called for providers that
        support the CREATE_MULTI_CHANNEL_PLAYER feature.

        :param protocol_id: Id of this provider's protocol of the multi-channel player.
        :param numbers: The number of each speaker, as the settings of the player name it,
            each number once.
        """
        raise NotImplementedError

    def get_multi_channel_layouts(self) -> dict[ChannelLayout, tuple[SpeakerChannel, ...]]:
        """
        Return the layouts this provider combines speakers into, each with its channels in order.

        Only called for providers that support the CREATE_MULTI_CHANNEL_PLAYER feature.
        """
        raise NotImplementedError

    def get_multi_channel_candidates(self) -> list[str]:
        """
        Return the ids of this provider's protocols that can be a speaker of a new multi-channel player.

        Only called for providers that support the CREATE_MULTI_CHANNEL_PLAYER feature.
        """
        raise NotImplementedError

    def get_multi_channel_candidate_channel_counts(self, protocol_id: str) -> list[int]:
        """
        Return how many channels a speaker can play together, each count in ascending order.

        Only called for providers that support the CREATE_MULTI_CHANNEL_PLAYER feature.

        :param protocol_id: An id that get_multi_channel_candidates returned.
        """
        raise NotImplementedError

    async def discover_players(self) -> None:
        """
        Register every device this provider knows of that has no attached protocol.

        Called when the provider is (re)loaded and on every discovery request of the players
        controller: when one of its players is enabled or, unless it is a group, removed, and
        when one of its protocols that is not attached moves to another player (in a merge, or
        when it is taken off its player) or is switched on again as an output. A provider that discovers its devices through mdns only does not need to
        implement this.
        """

    async def on_protocol_removed(self, protocol_id: str) -> None:
        """
        Handle a protocol of this provider whose player was removed for good.

        Called after the config of the protocol was deleted, also when this provider holds
        no object for it, such as for a device that has not connected since the server started.
        Override this to forget what the provider stores about the device outside the
        config of the protocol.

        :param protocol_id: ID of the removed protocol.
        """

    @property
    def protocols(self) -> list[PlayerProtocol]:
        """
        Return the protocol objects of this provider that the players controller holds.

        One that still waits for the player it belongs to is included (its ``player``
        is None).
        """
        # a provider owns these protocols, so it always sees all of them - narrowing this
        # to what some user happens to see corrupts the provider's own bookkeeping, such
        # as the grouping options it derives from this list.
        return list(self.mass.players.iter_protocols(self.instance_id))
