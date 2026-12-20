"""Tests for the stream URL of a member of a group that renders one stream for its members."""

from __future__ import annotations

from unittest.mock import MagicMock

from music_assistant_models.enums import MediaType
from music_assistant_models.player import PlayerMedia

from music_assistant.controllers.streams import StreamsController
from tests.common import bind_queue_id, use_queue_id_binding

MEMBER_URL = "http://mass:8097/ugp/ugp_1.mp3?player_id=member-1"


def _controller(
    shared_stream_url: str | None, member_protocol: MagicMock | None
) -> tuple[StreamsController, MagicMock, MagicMock]:
    """
    Return a streams controller, its mocked server and the protocol of the group of a member.

    :param shared_stream_url: What the group answers when it is asked for the url of its stream.
    :param member_protocol: The protocol that plays the member, None when it is not known.
    """
    controller = StreamsController.__new__(StreamsController)
    controller.mass = mass = MagicMock()
    use_queue_id_binding(mass.player_queues)
    bind_queue_id(mass.player_queues, "group-1")
    mass.players.get_output_protocol.return_value = member_protocol
    group_protocol = MagicMock()
    group_protocol.get_shared_stream_url.return_value = shared_stream_url
    mass.players.get_player.return_value = MagicMock(own_protocol=group_protocol)
    return controller, mass, group_protocol


def _media(mass: MagicMock) -> PlayerMedia:
    """
    Return the media a group hands a member.

    :param mass: The mocked server, which knows the queue of the group.
    """
    return PlayerMedia(
        uri=MEMBER_URL,
        media_type=MediaType.FLOW_STREAM,
        source_id=mass.player_queues.queue_id_for("group-1"),
    )


async def test_a_member_gets_the_url_its_group_gives_the_protocol_that_plays_it() -> None:
    """The group is asked for the url of its stream, for the protocol that plays the member."""
    wav_url = MEMBER_URL.replace(".mp3", ".wav")
    member_protocol = MagicMock()
    controller, mass, group_protocol = _controller(wav_url, member_protocol)
    media = _media(mass)

    url = await controller.resolve_stream_url("member-protocol-1", media)

    assert url == wav_url
    mass.players.get_player.assert_called_once_with("group-1")
    group_protocol.get_shared_stream_url.assert_called_once_with(media, member_protocol)


async def test_a_flow_stream_that_is_no_shared_stream_keeps_its_url() -> None:
    """Media no group claims as its stream plays from the url it carries."""
    controller, mass, _ = _controller(None, MagicMock())

    assert await controller.resolve_stream_url("member-protocol-1", _media(mass)) == MEMBER_URL


async def test_a_flow_stream_without_a_known_protocol_keeps_its_url() -> None:
    """Without the protocol that plays it, the url the media carries is used."""
    controller, mass, group_protocol = _controller(MEMBER_URL.replace(".mp3", ".wav"), None)

    assert await controller.resolve_stream_url("gone", _media(mass)) == MEMBER_URL
    group_protocol.get_shared_stream_url.assert_not_called()
