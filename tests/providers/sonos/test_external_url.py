"""Tests for a URL that something else than Music Assistant loaded on a Sonos speaker."""

import asyncio
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

from aiosonos.api.models import PlayBackState as SonosPlayBackState
from music_assistant_models.enums import MediaType
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.sonos.const import SOURCE_EXTERNAL
from music_assistant.providers.sonos.player import SonosPlayer
from music_assistant.providers.sonos.upnp import UPNP_ERRORS, ExternalTrack, parse_external_track
from tests.common import use_real_create_task
from tests.providers.sonos.test_foreign_session import (
    MEMBER,
    MEMBER_PLAYER,
    OUR_SESSION,
    SPEAKER,
    _mass,
    _queue_id,
    _report,
    _speaker,
    _stream_container,
    _update,
)

if TYPE_CHECKING:
    from aiosonos.api.models import MetadataStatus, PlaybackStatus
    from aiosonos.group import SonosGroup

URL = "http://192.168.0.3:8123/local/mp3/noise.mp3"
ART_PATH = "/getaa?u=http%3a%2f%2f192.168.0.3%3a8123%2flocal%2fmp3%2fnoise.mp3&v=454"
# what a Sonos speaker reports for a URL it was given without metadata
DIDL = (
    '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
    'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
    'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
    '<item id="-1" parentID="-1" restricted="true">'
    f'<res protocolInfo="http-get:*:audio/mpeg:*" duration="10:00:00">{URL}</res>'
    "<r:streamContent></r:streamContent>"
    f"<upnp:albumArtURI>{ART_PATH.replace('&', '&amp;')}</upnp:albumArtURI>"
    "<dc:title>noise.mp3</dc:title>"
    "<upnp:class>object.item.audioItem.musicTrack</upnp:class>"
    "</item></DIDL-Lite>"
)
POSITION_INFO = {"TrackURI": URL, "TrackMetaData": DIDL, "TrackDuration": "10:00:00"}
TRACK = ExternalTrack(
    uri=URL, title="noise.mp3", duration=36000, art_path=ART_PATH, artist=None, album=None
)
PLAYING = SonosPlayBackState.PLAYBACK_STATE_PLAYING
PAUSED = SonosPlayBackState.PLAYBACK_STATE_PAUSED
IDLE = SonosPlayBackState.PLAYBACK_STATE_IDLE


def _report_bare_url(
    group: SonosGroup, state: SonosPlayBackState = PLAYING, item_id: str = "item-1"
) -> None:
    """Let the speaker report a URL it was given over UPnP: a container that names nothing."""
    group._handle_playback_status_update(
        cast(
            "PlaybackStatus",
            {
                "playbackState": state,
                "itemId": item_id,
                "positionMillis": 12000,
                "availablePlaybackActions": {},
                "playModes": {},
            },
        )
    )
    group._handle_metadata_status_update(
        cast("MetadataStatus", {"container": {"_objectType": "container", "images": []}})
    )


def _external_speaker(
    track: ExternalTrack | None = TRACK,
) -> tuple[MagicMock, SonosPlayer, SonosGroup]:
    """Return a speaker whose UPnP answers with a track, and its group."""
    mass = _mass()
    use_real_create_task(mass)
    player = _speaker(mass)
    player.upnp = MagicMock(player_ip="192.168.0.57", location="http://192.168.0.57:1400/x")
    player.upnp.read_external_track = AsyncMock(return_value=track)
    group = player.client.player.group
    assert group is not None
    return mass, player, group


async def _settle() -> None:
    """Let the read of the track finish."""
    for _ in range(3):
        await asyncio.sleep(0)


def test_the_track_is_read_from_the_position_info() -> None:
    """Test the title, duration and art a speaker reports for a bare URL."""
    track = parse_external_track(POSITION_INFO)

    assert track == TRACK


def test_a_url_without_metadata_is_titled_by_its_file_name() -> None:
    """Test a speaker that reports no usable metadata still names what it plays."""
    for metadata in ("", "NOT_IMPLEMENTED", "<not-xml", None):
        track = parse_external_track(
            {"TrackURI": "http://host/dir/my%20song.mp3", "TrackMetaData": metadata}
        )

        assert track is not None
        assert track.title == "my song.mp3"
        assert track.duration is None


def test_a_speaker_that_plays_no_url_has_no_track() -> None:
    """Test an empty position info."""
    assert parse_external_track({"TrackURI": "", "TrackMetaData": DIDL}) is None


async def test_a_bare_url_is_an_external_source_with_its_media() -> None:
    """Test what a UPnP controller playing a file on the speaker shows as."""
    mass, player, group = _external_speaker()
    _report_bare_url(group)

    _update(mass, player)
    await _settle()

    assert player._attr_active_source == SOURCE_EXTERNAL
    media = player._attr_current_media
    assert isinstance(media, PlayerMedia)
    assert (media.uri, media.title, media.duration) == (URL, "noise.mp3", 36000)
    assert media.media_type == MediaType.TRACK
    # the art the speaker serves itself, proxied for clients outside the LAN
    image = cast("MagicMock", mass.metadata.get_image_url).call_args.args[0]
    assert image.path == f"http://192.168.0.57:1400{ART_PATH}"


async def test_a_member_shows_what_its_coordinator_plays() -> None:
    """Test a group member follows the coordinator's external source and track."""
    mass, leader, group = _external_speaker()
    member = _speaker(mass, MEMBER, MEMBER_PLAYER, leader=SPEAKER)
    cast("MagicMock", leader.client).player.group_members = [SPEAKER, MEMBER]
    _report_bare_url(group)

    _update(mass, leader, member)
    await _settle()

    assert member._attr_active_source == SOURCE_EXTERNAL
    assert member._attr_current_media is not None
    assert member._attr_current_media.title == "noise.mp3"
    leader.upnp.read_external_track.assert_awaited_once()  # type: ignore[attr-defined]


async def test_the_track_is_read_once_for_each_item() -> None:
    """Test a state update does not ask the speaker again, a new URL does."""
    mass, player, group = _external_speaker()
    read = cast("AsyncMock", player.upnp.read_external_track)
    _report_bare_url(group)
    _update(mass, player)
    await _settle()

    _report_bare_url(group)
    _update(mass, player)
    await _settle()
    assert read.await_count == 1

    _report_bare_url(group, item_id="item-2")
    _update(mass, player)
    await _settle()
    assert read.await_count == 2


async def test_a_speaker_that_does_not_answer_still_shows_the_source() -> None:
    """Test a failed UPnP read leaves the source and no media, and raises nothing."""
    mass, player, group = _external_speaker()
    cast("AsyncMock", player.upnp.read_external_track).side_effect = UPNP_ERRORS[0]("gone")
    _report_bare_url(group)

    _update(mass, player)
    await _settle()

    assert player._attr_active_source == SOURCE_EXTERNAL
    assert player._attr_current_media is None
    assert player._reading_external_track is False


async def test_an_idle_speaker_is_no_external_source() -> None:
    """Test an empty container of an idle speaker names no source and reads nothing."""
    mass, player, group = _external_speaker()
    _report_bare_url(group, IDLE)

    _update(mass, player)
    await _settle()

    assert player._attr_active_source is None
    cast("AsyncMock", player.upnp.read_external_track).assert_not_awaited()


async def test_a_speaker_found_paused_on_a_url_is_an_external_source() -> None:
    """Test a pause that began before we looked, such as at a restart of the server."""
    mass, player, group = _external_speaker()
    _report_bare_url(group, PAUSED)

    _update(mass, player)
    await _settle()

    assert player._attr_active_source == SOURCE_EXTERNAL
    assert player._attr_current_media is not None


async def test_a_read_that_ends_after_the_url_changed_shows_the_new_url() -> None:
    """Test the track of an earlier URL is dropped when the speaker answers late."""
    mass, player, group = _external_speaker()
    other = ExternalTrack(uri="http://host/other.mp3", title="other.mp3")
    gates = iter([asyncio.Event(), asyncio.Event()])
    first, second = next(gates), next(gates)
    reads = iter([(first, TRACK), (second, other)])

    async def _slow_read() -> ExternalTrack:
        gate, track = next(reads)
        await gate.wait()
        return track

    cast("AsyncMock", player.upnp.read_external_track).side_effect = _slow_read
    _report_bare_url(group)
    _update(mass, player)
    await _settle()
    # stopped, then another URL, while the first is still being asked for
    _report_bare_url(group, IDLE)
    _update(mass, player)
    _report_bare_url(group, item_id="item-2")
    _update(mass, player)

    first.set()
    await _settle()
    # what it answered is about the URL before
    shown_before = player._attr_current_media
    second.set()
    await _settle()

    assert shown_before is None
    assert player._attr_current_media is not None
    assert player._attr_current_media.title == "other.mp3"


async def test_a_pause_keeps_the_external_source_and_a_stop_ends_it() -> None:
    """Test pausing the URL keeps what it is, and the source goes when it stops."""
    mass, player, group = _external_speaker()
    _report_bare_url(group)
    _update(mass, player)
    await _settle()

    _report_bare_url(group, PAUSED)
    _update(mass, player)
    paused = (player._attr_active_source, player._attr_current_media is not None)

    _report_bare_url(group, IDLE)
    _update(mass, player)
    stopped = (player._attr_active_source, player._attr_current_media)

    assert paused == (SOURCE_EXTERNAL, True)
    assert stopped == (None, None)


async def test_our_own_stream_is_not_an_external_source() -> None:
    """Test what we loaded ourselves never takes the fallback, whatever it reports."""
    mass, player, group = _external_speaker()
    queue_id = _queue_id(mass)
    group.active_session_id = OUR_SESSION
    player.cloud_queue_id = queue_id
    _report(group, _stream_container(queue_id))

    _update(mass, player)
    await _settle()

    assert player._attr_active_source != SOURCE_EXTERNAL
    cast("AsyncMock", player.upnp.read_external_track).assert_not_awaited()
