"""Tests for the cloud queue and stream urls of a speaker that leads a sync group."""

import json
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosonos.api.models import PlayBackState as SonosPlayBackState
from music_assistant_models.enums import MediaType, PlayerType
from music_assistant_models.player import PlayerMedia

from music_assistant.models.player import Player
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.providers.sonos.cloud_queue import SonosCloudQueue
from music_assistant.providers.sonos.player import SonosPlayer
from music_assistant.providers.sonos.provider import SonosPlayerProvider
from tests.common import bind_queue_id, use_queue_id_binding
from tests.providers.sonos.test_cloud_queue import (
    QUEUE_ID,
    _FakeQueues,
    _loads_into_a_session,
    _make_cloud_queue,
    _make_player,
    _make_queue_item,
)

BASE_URL = "http://ma:8097"
OWN_PLAYER_ID = "own_player"
GROUP_PLAYER_ID = "sync_group"
SPEAKER_URL = f"{BASE_URL}/sonos_queue/sonos_player/v2.3/"
LEADER_TAG = "1ead0000"
OTHER_TAG = "07e40000"
GROUP_PATH = f"{QUEUE_ID}/{LEADER_TAG}"
ENDPOINTS = ("itemWindow", "version", "context", "timePlayed")


def _player_of(protocol: PlayerProtocol, player_type: PlayerType = PlayerType.PLAYER) -> MagicMock:
    """Return a player of the given type that the given protocol stands for and renders."""
    player = MagicMock(spec=Player, type=player_type, own_protocol=protocol)
    player.resolve_output_protocol.return_value = protocol
    return player


def _protocol_rendered_by(renderer: PlayerProtocol | None) -> MagicMock:
    """Return a protocol whose streams the given protocol renders, itself when None."""
    protocol = MagicMock(spec=PlayerProtocol)
    protocol.resolve_output_protocol.return_value = renderer or protocol
    return protocol


def _make_speaker() -> tuple[SonosPlayer, dict[str, MagicMock]]:
    """
    Create a speaker whose loads of the queue are read back as the speaker reads them.

    :return: The speaker, and the players by id the queues belong to.
    """
    speaker, _ = _make_player([_make_queue_item(f"track{i}") for i in range(3)])
    speaker._provider = MagicMock(protocols=[speaker])
    players: dict[str, MagicMock] = {OWN_PLAYER_ID: _player_of(speaker)}
    mass = cast("MagicMock", speaker.mass)
    mass.players.get_player = MagicMock(side_effect=players.get)
    mass.streams.base_url = BASE_URL
    mass.streams.resolve_stream_url.side_effect = lambda player_id, _media, queue_index=None: (
        f"{player_id}/{queue_index}"
    )
    client = MagicMock()
    client.player.is_passive = False

    async def _read_window(*_args: object, item_id: str, **_kwargs: object) -> None:
        await speaker.build_cloud_queue_window(item_id)

    _loads_into_a_session(client.player.group, _read_window)
    speaker.client = client
    return speaker, players


def _group(speaker: SonosPlayer) -> MagicMock:
    """Return the mocked group the speaker coordinates."""
    return cast("MagicMock", cast("MagicMock", speaker.client).player.group)


async def _load(speaker: SonosPlayer, media: PlayerMedia) -> tuple[str, list[str]]:
    """
    Play media on a speaker.

    :return: The url of the cloud queue it loaded, and the stream urls of the window it read.
    """
    group = _group(speaker)
    group.play_cloud_queue.reset_mock()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SonosPlayer, "flow_mode", property(lambda _self: False))
        await speaker.play_media(media)
    cloud_queue_url = group.play_cloud_queue.await_args.args[0]
    window = await speaker.build_cloud_queue_window(None)
    return cloud_queue_url, [media.uri for media in window.items]


def _queue_media(queue_id: str = QUEUE_ID) -> PlayerMedia:
    """Return the media of the first item of a queue."""
    return PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        source_id=queue_id,
        queue_item_id="track0",
        queue_session_id="session",
    )


def _queue_url(speaker: SonosPlayer, queue_id: str = QUEUE_ID) -> str:
    """Return the url of the cloud queue of a queue a speaker loaded, with the speaker's tag."""
    return f"{BASE_URL}/sonos_queue/{queue_id}/{speaker.cloud_queue_path_tag}/v2.3/"


def _path_of(cloud_queue_url: str) -> str:
    """Return the path a speaker reads the cloud queue under, from its url."""
    return cloud_queue_url.removeprefix(f"{BASE_URL}/sonos_queue/").removesuffix("/v2.3/")


async def _lead_the_group(speaker: SonosPlayer, players: dict[str, MagicMock]) -> str:
    """
    Let a speaker load the queue of a sync group it leads.

    :return: The url of the cloud queue it loaded.
    """
    players[QUEUE_ID] = _player_of(_protocol_rendered_by(speaker), PlayerType.GROUP)

    cloud_queue_url, stream_urls = await _load(speaker, _queue_media())

    assert cloud_queue_url == _queue_url(speaker)
    assert stream_urls == [f"{QUEUE_ID}/{i}" for i in range(3)]
    return cloud_queue_url


async def test_the_leader_of_a_sync_group_loads_its_queue_and_renders_the_group() -> None:
    """Test the cloud queue path and the stream urls of a sync group's queue name the queue."""
    speaker, players = _make_speaker()

    await _lead_the_group(speaker, players)

    assert speaker._renders_group_queue
    assert speaker.cloud_queue_path_tag is not None


async def test_the_streams_of_a_sync_group_are_asked_for_under_its_queue() -> None:
    """Test the stream urls of a sync group's queue name its queue, not the group's player."""
    speaker, players = _make_speaker()
    queues = cast("_FakeQueues", speaker.mass.player_queues)
    use_queue_id_binding(queues)
    queue_id = queues.queue_id = bind_queue_id(queues, GROUP_PLAYER_ID)
    players[GROUP_PLAYER_ID] = _player_of(_protocol_rendered_by(speaker), PlayerType.GROUP)

    cloud_queue_url, stream_urls = await _load(speaker, _queue_media(queue_id))
    flow_media = await speaker._flow_item_media(_queue_media(queue_id))

    # the stream server finds the speaker that renders the group by the group's queue
    assert cloud_queue_url == _queue_url(speaker, queue_id)
    assert stream_urls == [f"{queue_id}/{i}" for i in range(3)]
    assert flow_media.uri == f"{queue_id}/None"


@pytest.mark.parametrize(
    ("owner", "renderer_id"),
    [
        ("own queue", QUEUE_ID),
        ("universal group", QUEUE_ID),
        ("sync group led over airplay", QUEUE_ID),
        ("another player", "sonos_player"),
        ("unknown player", "sonos_player"),
    ],
)
async def test_any_other_queue_is_no_group_the_speaker_renders(
    owner: str, renderer_id: str
) -> None:
    """
    Test a queue that is no sync group's this speaker renders is loaded under the queue too.

    Its streams are asked for under the queue for the speaker's own queue or a group's, and
    under the speaker for any other.
    """
    speaker, players = _make_speaker()
    await _lead_the_group(speaker, players)
    tag = speaker.cloud_queue_path_tag
    if owner == "own queue":
        # also what a group made by hand plays: the queue of the speaker that leads it
        speaker._player = players[QUEUE_ID] = _player_of(speaker)
    elif owner == "universal group":
        players[QUEUE_ID] = _player_of(_protocol_rendered_by(None), PlayerType.GROUP)
    elif owner == "sync group led over airplay":
        players[QUEUE_ID] = _player_of(
            _protocol_rendered_by(MagicMock(spec=PlayerProtocol)), PlayerType.GROUP
        )
    elif owner == "another player":
        # a member's queue its group plays through this speaker
        players[QUEUE_ID] = _player_of(MagicMock(spec=PlayerProtocol))
    else:
        del players[QUEUE_ID]

    cloud_queue_url, stream_urls = await _load(speaker, _queue_media())

    assert cloud_queue_url == _queue_url(speaker)
    assert speaker.cloud_queue_path_tag == tag
    assert stream_urls == [f"{renderer_id}/{i}" for i in range(3)]
    assert speaker._renders_group_queue is False


async def test_an_announcement_is_loaded_under_the_speaker() -> None:
    """Test an announcement names the speaker, while the group's queue stays served."""
    speaker, players = _make_speaker()
    await _lead_the_group(speaker, players)
    tag = speaker.cloud_queue_path_tag
    cast("MagicMock", speaker.mass).streams.get_announcement_duration = AsyncMock(return_value=3)
    group = _group(speaker)
    group.play_cloud_queue = AsyncMock()

    await speaker.play_media(
        PlayerMedia(uri="http://announcement", media_type=MediaType.ANNOUNCEMENT)
    )

    assert group.play_cloud_queue.await_args.args[0] == SPEAKER_URL
    assert speaker._renders_group_queue
    assert speaker.cloud_queue_path_tag == tag


async def test_a_stop_forgets_the_group_and_keeps_the_tag() -> None:
    """Test a stopped speaker no longer renders the group, and still answers its path."""
    speaker, players = _make_speaker()
    await _lead_the_group(speaker, players)
    tag = speaker.cloud_queue_path_tag
    _group(speaker).stop = AsyncMock()
    speaker._player = MagicMock(spec=Player)
    speaker.update_state = MagicMock()  # type: ignore[misc, method-assign]

    await speaker.stop()

    assert speaker._renders_group_queue is False
    assert speaker.cloud_queue_path_tag == tag


def _make_household(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[SonosCloudQueue, SonosPlayer, SonosPlayer]:
    """
    Create the cloud queue of two speakers, the second of which leads the group's queue.

    :return: The cloud queue, the other speaker and the leader.
    """
    other, _ = _make_player([_make_queue_item("other0")])
    other._protocol_id = "sonos_other"
    other.cloud_queue_id = "other_queue"
    other.cloud_queue_path_tag = OTHER_TAG
    other.cloud_queue_version = 2.0
    leader, _ = _make_player([_make_queue_item(f"track{i}") for i in range(3)])
    leader.cloud_queue_path_tag = LEADER_TAG
    leader._renders_group_queue = True
    leader.cloud_queue_version = 7.0
    speakers = [other, leader]
    monkeypatch.setattr(SonosPlayerProvider, "protocols", property(lambda _self: speakers))
    return _make_cloud_queue(), other, leader


def _request(path: str, endpoint: str, body: object = None) -> MagicMock:
    """Return a request of a speaker to an endpoint of the cloud queue under the given path."""
    request = MagicMock()
    request.path = f"/sonos_queue/{path}/v2.3/{endpoint}"
    request.query = {}
    request.json = AsyncMock(return_value=body)
    return request


@pytest.mark.parametrize(
    ("path", "served_for"),
    [
        (GROUP_PATH, "leader"),
        (f"other_queue/{OTHER_TAG}", "other"),
        # the queue a path names is the one its speaker was loaded with, and is not compared
        (f"{QUEUE_ID}/{OTHER_TAG}", "other"),
        ("sonos_other", "other"),
        ("sonos_player", "leader"),
        (QUEUE_ID, None),
        (f"{QUEUE_ID}/0000beef", None),
    ],
)
def test_a_path_is_served_for_the_speaker_with_its_tag_or_its_id(
    monkeypatch: pytest.MonkeyPatch, path: str, served_for: str | None
) -> None:
    """Test a path with a tag reaches the speaker that holds the tag, one without the speaker."""
    cloud_queue, other, leader = _make_household(monkeypatch)
    path_id, _, tag = path.partition("/")

    speaker = cloud_queue._speaker_for(path_id, tag or None)

    assert speaker is {"leader": leader, "other": other, None: None}[served_for]


@pytest.mark.parametrize("endpoint", ["itemWindow", "version", "context"])
async def test_the_group_path_is_answered_by_the_speaker_with_its_queue(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    """Test each endpoint under the group's path answers from the speaker that loaded it."""
    cloud_queue, _, _ = _make_household(monkeypatch)

    response = await cloud_queue.handle_request(_request(GROUP_PATH, endpoint))

    assert response.status == 200
    body = json.loads(response.text or "{}")
    assert body["queueVersion"] == "7.0"
    if endpoint == "itemWindow":
        assert [item["id"] for item in body["items"]] == [f"track{i}@0" for i in range(3)]
    if endpoint == "context":
        assert body["container"]["id"]["objectId"] == f"mass:{QUEUE_ID}"


async def test_a_position_report_under_the_group_path_reaches_the_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test the speaker that loaded the group's queue takes the position reported under it."""
    cloud_queue, other, leader = _make_household(monkeypatch)
    for speaker in (other, leader):
        speaker._attr_current_media = PlayerMedia(uri="track0", queue_item_id="track0")
        speaker.update_elapsed_time = MagicMock()  # type: ignore[method-assign]
    report = {"items": [{"type": "update", "id": "track0@0", "positionMillis": 5000}]}

    response = await cloud_queue.handle_request(_request(GROUP_PATH, "timePlayed", report))

    assert response.status == 204
    cast("MagicMock", leader.update_elapsed_time).assert_called_once_with(5.0)
    cast("MagicMock", other.update_elapsed_time).assert_not_called()


@pytest.mark.parametrize("queue", ["a sync group's", "a speaker's own"])
async def test_a_load_retires_the_path_of_a_speaker_that_missed_its_stop(
    monkeypatch: pytest.MonkeyPatch, queue: str
) -> None:
    """
    Test a load refuses the path of a speaker that missed its stop.

    That speaker's path gets 501 on every endpoint, and it fails both checks before a group's
    hand-over.
    """
    lost, lost_players = _make_speaker()
    leader, players = _make_speaker()
    leader._protocol_id = "sonos_leader"
    speakers = [lost, leader]
    for speaker in speakers:
        speaker._provider = MagicMock(protocols=speakers)
        _group(speaker).playback_state = SonosPlayBackState.PLAYBACK_STATE_PLAYING
    monkeypatch.setattr(SonosPlayerProvider, "protocols", property(lambda _self: speakers))
    monkeypatch.setattr(SonosPlayer, "_plays_item_in_parts", lambda _self, _group: True)
    group_queue = queue == "a sync group's"
    if group_queue:
        lost_url = await _lead_the_group(lost, lost_players)
    else:
        lost_players[QUEUE_ID] = _player_of(lost)
        lost_url, _ = await _load(lost, _queue_media())
    assert lost.can_hand_over_session is group_queue
    assert lost._sync_group_plays_on() is group_queue

    # the speaker drops off the network before it is stopped, and the queue is loaded elsewhere
    if group_queue:
        await _lead_the_group(leader, players)
    else:
        players[QUEUE_ID] = _player_of(leader)
        await _load(leader, _queue_media())

    assert lost.cloud_queue_id == QUEUE_ID
    assert lost.cloud_queue_path_tag is None
    assert lost._renders_group_queue is False
    assert not lost.can_hand_over_session
    assert not lost._sync_group_plays_on()
    assert leader.can_hand_over_session is group_queue
    assert leader._sync_group_plays_on() is group_queue
    # what it asks once it is back reaches no speaker and no queue
    lost.on_cloud_queue_read = MagicMock()  # type: ignore[method-assign]
    lost.update_elapsed_time = MagicMock()  # type: ignore[method-assign]
    errors = MagicMock()
    monkeypatch.setattr(SonosCloudQueue, "_handle_reported_playback_error", errors)
    cloud_queue = _make_cloud_queue()
    report = {
        "items": [
            {"type": "update", "id": "track0@1", "positionMillis": 0, "error": "ERROR_FAILED"},
            {"type": "update", "id": "track0@1", "positionMillis": 5000},
        ]
    }
    for endpoint in ENDPOINTS:
        response = await cloud_queue.handle_request(_request(_path_of(lost_url), endpoint, report))
        assert response.status == 501
    lost.on_cloud_queue_read.assert_not_called()
    lost.update_elapsed_time.assert_not_called()
    errors.assert_not_called()
    response = await cloud_queue.handle_request(_request(_path_of(_queue_url(leader)), "version"))
    assert json.loads(response.text or "{}")["queueVersion"] == str(leader.cloud_queue_version)
    assert leader.cloud_queue_version != lost.cloud_queue_version


async def test_a_path_whose_tag_no_speaker_holds_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test a queue's path is refused once no speaker holds its tag, the speakers' are not."""
    cloud_queue, other, leader = _make_household(monkeypatch)
    assert (await cloud_queue.handle_request(_request(GROUP_PATH, "version"))).status == 200

    leader.cloud_queue_path_tag = None

    for endpoint in ENDPOINTS:
        assert (
            await cloud_queue.handle_request(_request(GROUP_PATH, endpoint, {"items": []}))
        ).status == 501
    for speaker in (other, leader):
        response = await cloud_queue.handle_request(_request(speaker.protocol_id, "version"))
        assert response.status == 200
