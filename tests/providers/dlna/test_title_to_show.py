"""Tests for the title a DLNA renderer gets to show."""

from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import defusedxml.ElementTree as DefusedET
import pytest
from music_assistant_models.enums import MediaType

from music_assistant.models.player import PlayerMedia
from music_assistant.providers.dlna.constants import CONF_FULL_TRACK_INFO_IN_TITLE
from music_assistant.providers.dlna.player import DLNAPlayer
from tests.common import MockProvider

STREAM_URL = "http://192.168.1.2:8097/single/session1/queue1/q2/renderer.flac"
TRACK = PlayerMedia(
    uri="library://track/1",
    media_type=MediaType.TRACK,
    title="Buena",
    artist="Morphine",
    album="Cure for Pain",
    duration=198,
    queue_item_id="q2",
)


def _player(*, full_track_info: bool) -> tuple[DLNAPlayer, MagicMock]:
    """
    Return a renderer and its mocked device.

    :param full_track_info: The value of the setting that puts all track info in the title.
    """
    provider = MockProvider("dlna", instance_id="dlna_test")
    provider.mass.streams.resolve_stream_url = AsyncMock(return_value=STREAM_URL)
    provider.mass.streams.stream_url_serves_as_file = MagicMock(return_value=False)
    device = MagicMock()
    device.can_stop = False
    for command in (
        "async_set_transport_uri",
        "async_set_next_transport_uri",
        "async_wait_for_can_play",
        "async_play",
    ):
        setattr(device, command, AsyncMock())
    player = DLNAPlayer(
        provider,  # type: ignore[arg-type]
        "renderer",
        "http://192.168.1.50:8080/description.xml",
        device,
    )
    values = {CONF_FULL_TRACK_INFO_IN_TITLE: full_track_info}
    player.get_config_value = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda key, **_kwargs: values.get(key)
    )
    return player, device


async def _shown(player: DLNAPlayer, device: MagicMock, media: PlayerMedia) -> set[str | None]:
    """Return the titles a renderer gets for media that starts now and media that plays next."""
    await player.play_media(media)
    await player.enqueue_next_media(media)
    return {
        DefusedET.fromstring(command.await_args.args[2]).findtext(
            ".//{http://purl.org/dc/elements/1.1/}title"
        )
        for command in (device.async_set_transport_uri, device.async_set_next_transport_uri)
    }


@pytest.mark.parametrize(
    ("full_track_info", "title"),
    [(False, "Buena"), (True, "Buena - Morphine - Cure for Pain")],
)
async def test_the_setting_puts_artist_and_album_in_the_title(
    full_track_info: bool, title: str
) -> None:
    """A renderer that shows only a title gets all track info in it when the setting is on."""
    player, device = _player(full_track_info=full_track_info)

    with patch.object(DLNAPlayer, "flow_mode", PropertyMock(return_value=False)):
        assert await _shown(player, device, TRACK) == {title}

    assert TRACK.title == "Buena"


async def test_missing_track_info_leaves_no_loose_separator() -> None:
    """A radio station has no artist or album to add."""
    player, device = _player(full_track_info=True)
    station = PlayerMedia(uri="library://radio/1", media_type=MediaType.RADIO, title="Station")

    with patch.object(DLNAPlayer, "flow_mode", PropertyMock(return_value=False)):
        assert await _shown(player, device, station) == {"Station"}


async def test_a_continuous_stream_keeps_the_plain_title() -> None:
    """One title stays on the display for the whole continuous stream."""
    player, device = _player(full_track_info=True)

    with patch.object(DLNAPlayer, "flow_mode", PropertyMock(return_value=True)):
        assert await _shown(player, device, TRACK) == {"Buena"}
