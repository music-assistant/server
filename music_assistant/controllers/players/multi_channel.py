"""
Multi-Channel Commands Mixin for the Player Controller.

The API commands that combine the speakers of a provider into one multi-channel player and
change its speakers.

This module provides the MultiChannelCommandsMixin class which is inherited by
PlayerController to add the multi-channel commands.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from music_assistant_models.auth import Scope
from music_assistant_models.enums import PlayerType, ProviderFeature, SpeakerChannel
from music_assistant_models.errors import (
    InvalidDataError,
    PlayerUnavailableError,
    ProviderUnavailableError,
    UnsupportedFeaturedException,
)

from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    has_player_access,
)
from music_assistant.helpers.api import api_command
from music_assistant.models.player import Player
from music_assistant.models.player_provider import PlayerProvider

from .base import _PlayerControllerBase

if TYPE_CHECKING:
    from collections.abc import Iterable


class MultiChannelCommandsMixin(_PlayerControllerBase):
    """Mixin class providing the multi-channel commands for PlayerController."""

    @api_command("players/create_multi_channel_player", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def create_multi_channel_player(
        self,
        provider: str,
        name: str,
        members: dict[str, SpeakerChannel | list[SpeakerChannel]],
    ) -> Player:
        """
        Combine speakers into one new multi-channel player.

        The output of each speaker on the provider moves into the new player. A player that
        has no other output left is removed, with its settings and its queue.

        A speaker plays one channel, or front left and front right together when it takes
        two-channel audio. In a player with a center, surround or rear speakers a speaker can
        play any of its channels together when it takes audio of that many channels. One
        speaker on front center with a subwoofer plays front left and front right when it
        takes two-channel audio, else the mono sum on front center.

        :param provider: The provider (id) whose speakers to combine.
        :param name: Name of the new player.
        :param members: The channel, or the list of channels, each speaker plays, by the player
            id of the speaker.
        """
        provider_instance = self._get_multi_channel_provider(provider)
        if not (name := name.strip()):
            raise InvalidDataError("A multi-channel player needs a name")
        speakers = self._get_multi_channel_speakers(provider_instance, members.items())
        return await provider_instance.create_multi_channel_player(name, speakers)

    @api_command("players/add_multi_channel_speaker", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def add_multi_channel_speaker(
        self,
        player_id: str,
        speaker: str,
        channel: SpeakerChannel | list[SpeakerChannel],
        second_speaker: str | None = None,
        second_channel: SpeakerChannel | list[SpeakerChannel] | None = None,
    ) -> None:
        """
        Add a speaker to a multi-channel player, on channels of its own.

        The output of the speaker on the provider of the player moves into the player. A player
        that has no other output left is removed, with its settings and its queue.

        Two speakers that only together make up a layout with the player are added in one call,
        both or none of them.

        :param player_id: The player id of the multi-channel player.
        :param speaker: The player id of the speaker.
        :param channel: The channel the speaker plays, or a list of channels for a speaker
            that takes audio of that many channels.
        :param second_speaker: The player id of a second speaker, another one than the first.
        :param second_channel: The channel, or the list of channels, the second speaker plays.
        """
        provider_instance, protocol_id = self._get_multi_channel_player(player_id)
        members = [(speaker, channel)]
        if second_speaker is not None and second_channel is not None:
            members.append((second_speaker, second_channel))
        elif second_speaker is not None or second_channel is not None:
            raise InvalidDataError("A second speaker and its channel go together")
        await provider_instance.add_multi_channel_speakers(
            protocol_id, self._get_multi_channel_speakers(provider_instance, members)
        )

    @api_command("players/remove_multi_channel_speaker", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def remove_multi_channel_speaker(
        self, player_id: str, number: int, second_number: int | None = None
    ) -> None:
        """
        Remove a speaker from a multi-channel player, which plays on with its other speakers.

        The speaker comes back as a player of its own. A speaker without which the others make
        up no layout stays: taking the player apart is removing the player.

        Two speakers without which the others still make up a layout are removed in one call,
        both or none of them.

        :param player_id: The player id of the multi-channel player.
        :param number: The number of the speaker, as its settings name it (speaker_<number>_*).
        :param second_number: The number of a second speaker, another one than the first.
        """
        provider_instance, protocol_id = self._get_multi_channel_player(player_id)
        if second_number == number:
            raise InvalidDataError("A removal names each speaker once")
        numbers = (number,) if second_number is None else (number, second_number)
        await provider_instance.remove_multi_channel_speakers(protocol_id, numbers)

    @api_command("players/multi_channel_candidates", required_scope=Scope.PLAYERS_READ)
    def multi_channel_candidates(self, provider: str) -> list[str]:
        """
        Return the players whose speaker can go up in a new multi-channel player.

        :param provider: The provider (id) whose speakers to combine.
        :return: The player ids, of the players the current user may use.
        """
        return list(self._get_multi_channel_candidates(self._get_multi_channel_provider(provider)))

    @api_command(
        "players/multi_channel_candidate_channel_counts", required_scope=Scope.PLAYERS_READ
    )
    def multi_channel_candidate_channel_counts(self, provider: str) -> dict[str, list[int]]:
        """
        Return how many channels the speaker of each candidate can play together.

        A speaker that can play 1, 2 and 6 channels together can not play 3, 4 or 5. Which
        channels go together also depends on the layout of the multi-channel player.

        :param provider: The provider (id) whose speakers to combine.
        :return: The channel counts in ascending order, by the player ids that
            `players/multi_channel_candidates` returns.
        """
        provider_instance = self._get_multi_channel_provider(provider)
        return {
            player_id: provider_instance.get_multi_channel_candidate_channel_counts(protocol_id)
            for player_id, protocol_id in self._get_multi_channel_candidates(
                provider_instance
            ).items()
        }

    @api_command("players/multi_channel_layouts", required_scope=Scope.PLAYERS_READ)
    def multi_channel_layouts(self, provider: str) -> dict[str, list[SpeakerChannel]]:
        """
        Return the layouts a provider combines speakers into, each with its channels in order.

        :param provider: The provider (id) whose speakers to combine.
        :return: The channels of each layout, by the value of the layout (such as "2.1").
        """
        layouts = self._get_multi_channel_provider(provider).get_multi_channel_layouts()
        return {layout.value: list(channels) for layout, channels in layouts.items()}

    def _get_multi_channel_candidates(self, provider: PlayerProvider) -> dict[str, str]:
        """
        Return the players the current user may use whose speaker can go up in a new player.

        :param provider: The provider that combines speakers.
        :return: The id of the protocol of each speaker, by the player id.
        """
        current_user = get_current_user()
        candidates: dict[str, str] = {}
        for protocol_id in provider.get_multi_channel_candidates():
            player = self.get_player_by_protocol(protocol_id)
            if (
                player is not None
                and player.player_id not in candidates
                and has_player_access(current_user, player.player_id, player)
            ):
                candidates[player.player_id] = protocol_id
        return candidates

    def _get_multi_channel_player(self, player_id: str) -> tuple[PlayerProvider, str]:
        """
        Return the provider and the own protocol of a multi-channel player it combined.

        :param player_id: The player id of the multi-channel player.
        :raises PlayerUnavailableError: When the player is not there.
        :raises UnsupportedFeaturedException: When it is no multi-channel player a provider
            combined.
        """
        if not (player := self.get_player(player_id)):
            raise PlayerUnavailableError(f"Player {player_id} not found")
        if player.type != PlayerType.MULTI_CHANNEL or (protocol := player.own_protocol) is None:
            raise UnsupportedFeaturedException(f"Player {player.name} is no multi-channel player")
        return self._get_multi_channel_provider(protocol.provider_id), protocol.protocol_id

    def _get_multi_channel_speakers(
        self,
        provider: PlayerProvider,
        members: Iterable[tuple[str, SpeakerChannel | list[SpeakerChannel]]],
    ) -> dict[str, tuple[SpeakerChannel, ...]]:
        """
        Return the channels of each speaker by the id of its protocol on the provider.

        :param provider: The provider that combines speakers.
        :param members: The player id of each speaker with its channel or list of channels.
        :raises PlayerUnavailableError: When a player is not there.
        :raises UnsupportedFeaturedException: When a player has no output of the provider.
        :raises InvalidDataError: When a speaker is named twice, a speaker has no channel or an
            unknown one, or two speakers name the same channel.
        """
        speakers: dict[str, tuple[SpeakerChannel, ...]] = {}
        for player_id, channel in members:
            protocol_id = self._get_multi_channel_speaker(player_id, provider)
            if protocol_id in speakers:
                raise InvalidDataError("Every speaker is named once")
            channels = _speaker_channels(channel)
            taken = {taken for other in speakers.values() for taken in other}
            if not channels or SpeakerChannel.UNKNOWN in channels or taken.intersection(channels):
                raise InvalidDataError("Every speaker needs a channel of its own")
            speakers[protocol_id] = channels
        return speakers

    def _get_multi_channel_speaker(self, player_id: str, provider: PlayerProvider) -> str:
        """
        Return the id of the protocol of a speaker on the provider that combines it.

        :param player_id: The player id of the speaker.
        :param provider: The provider that combines speakers.
        :raises PlayerUnavailableError: When the player is not there.
        :raises UnsupportedFeaturedException: When the player has no output of the provider.
        """
        if not (player := self.get_player(player_id)):
            raise PlayerUnavailableError(f"Player {player_id} not found")
        protocol = next(
            (
                protocol
                for protocol in player.attached_protocols.values()
                if protocol.provider_id == provider.instance_id
            ),
            None,
        )
        if protocol is None:
            raise UnsupportedFeaturedException(
                f"Player {player.name} has no output of provider {provider.instance_id}"
            )
        return protocol.protocol_id

    def _get_multi_channel_provider(self, provider: str) -> PlayerProvider:
        """
        Return the provider that combines speakers into multi-channel players.

        :param provider: The provider (id).
        :raises ProviderUnavailableError: When the provider is not loaded.
        :raises UnsupportedFeaturedException: When the provider can not combine speakers.
        """
        if not (provider_instance := self.mass.get_provider(provider)):
            raise ProviderUnavailableError(f"Provider {provider} not found")
        provider_instance = cast("PlayerProvider", provider_instance)
        if ProviderFeature.CREATE_MULTI_CHANNEL_PLAYER not in provider_instance.supported_features:
            raise UnsupportedFeaturedException(
                f"Provider {provider} does not support creating multi-channel players"
            )
        return provider_instance


def _speaker_channels(channel: SpeakerChannel | list[SpeakerChannel]) -> tuple[SpeakerChannel, ...]:
    """Return the channels of a speaker, given as one channel or as a list of channels."""
    return (channel,) if isinstance(channel, SpeakerChannel) else tuple(channel)
