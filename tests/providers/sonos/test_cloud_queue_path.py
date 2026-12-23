"""Tests for the path a Sonos speaker reads its cloud queue under, and what answers it."""

import json
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.player import PlayerMedia
from music_assistant_models.queue_item import QueueItem

from music_assistant.models.player import Player
from music_assistant.providers.sonos.cloud_queue import SonosCloudQueue
from music_assistant.providers.sonos.const import SOURCE_TV
from music_assistant.providers.sonos.player import SonosPlayer
from music_assistant.providers.sonos.provider import SonosPlayerProvider
from tests.providers.sonos.test_cloud_queue import (
    QUEUE_ID,
    _FakeQueues,
    _loads_into_a_session,
    _make_cloud_queue,
    _make_player,
)
from tests.providers.sonos.test_group_handover import _Queues
from tests.providers.sonos.test_group_queue import (
    BASE_URL,
    ENDPOINTS,
    _group,
    _lead_the_group,
    _load,
    _make_speaker,
    _path_of,
    _player_of,
    _queue_media,
    _queue_url,
    _request,
)

OTHER_QUEUE_ID = "other_queue"
RELEASES = ["a stop", "an eviction", "a selected source", "a stream"]
# a report on the first track of the first load, which a later load makes stale
STALE_REPORT = {"items": [{"type": "update", "id": "track0@1", "positionMillis": 5000}]}
# a report on the first track of the second load
RELOADED_REPORT = {"items": [{"type": "update", "id": "track0@2", "positionMillis": 5000}]}


def _serve(monkeypatch: pytest.MonkeyPatch, *speakers: SonosPlayer) -> SonosCloudQueue:
    """Return the cloud queue of a household of the given speakers."""
    monkeypatch.setattr(SonosPlayerProvider, "protocols", property(lambda _self: list(speakers)))
    return _make_cloud_queue()


async def _replies(
    cloud_queue: SonosCloudQueue, path: str, report: object = None
) -> list[tuple[int, object]]:
    """
    Return the status and body each endpoint answers under a path, in the order of ENDPOINTS.

    :param report: The report sent to timePlayed, one without items when None.
    """
    replies: list[tuple[int, object]] = []
    for endpoint in ENDPOINTS:
        body = report or {"items": []}
        response = await cloud_queue.handle_request(_request(path, endpoint, body))
        replies.append((response.status, json.loads(response.text) if response.text else None))
    return replies


async def _load_queue(speaker: SonosPlayer, players: dict[str, MagicMock], queue: str) -> str:
    """
    Let a speaker load the first item of a queue.

    :param queue: Whose queue it is: the speaker's own, or that of a sync group it leads.
    :return: The url of the cloud queue it loaded.
    """
    if queue == "a sync group's":
        return await _lead_the_group(speaker, players)
    speaker._player = players[QUEUE_ID] = _player_of(speaker)
    cloud_queue_url, _ = await _load(speaker, _queue_media())
    return cloud_queue_url


def _with_another_queue(speaker: SonosPlayer) -> None:
    """
    Give a speaker's server another queue with tracks of its own, which is no player's.

    Its stream urls show the session, the queue, the position and the renderer they name, and
    ask for FLAC.
    """
    other = _FakeQueues(
        [
            QueueItem(
                queue_id=OTHER_QUEUE_ID, queue_item_id=f"other{i}", name=f"other{i}", duration=180
            )
            for i in range(2)
        ]
    )
    other.queue_id = OTHER_QUEUE_ID
    mass = cast("MagicMock", speaker.mass)
    mass.player_queues = _Queues(
        {QUEUE_ID: cast("_FakeQueues", mass.player_queues), OTHER_QUEUE_ID: other}
    )
    mass.streams.resolve_stream_url.side_effect = lambda renderer_id, media, queue_index=None: (
        f"{media.queue_session_id}/{media.source_id}/{queue_index}/{renderer_id}.flac"
    )


def _live_source() -> PlayerMedia:
    """Return the media of a live source the speaker plays as a stream item."""
    return PlayerMedia(
        uri="http://source/live",
        media_type=MediaType.AUDIO_SOURCE,
        source_id="line_in",
        queue_session_id="source-session",
    )


async def _let_go(speaker: SonosPlayer, release: str) -> None:
    """Let a speaker let go of the queue it holds, in the given way."""
    speaker._player = MagicMock(spec=Player)
    speaker.update_state = MagicMock()  # type: ignore[method-assign, misc]
    group = _group(speaker)
    if release == "a stop":
        group.stop = AsyncMock()
        await speaker.stop()
    elif release == "an eviction":
        speaker._release_evicted_queue(QUEUE_ID)
    elif release == "a selected source":
        cast("MagicMock", speaker.client).player.load_home_theater_playback = AsyncMock()
        await speaker.select_source(SOURCE_TV)
    else:
        cast("MagicMock", speaker.provider).mass = speaker.mass
        group.play_stream_url = AsyncMock()
        await speaker.play_media(PlayerMedia(uri="http://radio/live", media_type=MediaType.RADIO))


async def _announce(speaker: SonosPlayer) -> None:
    """Let a speaker play an announcement."""
    cast("MagicMock", speaker.mass).streams.get_announcement_duration = AsyncMock(return_value=3)
    await speaker.play_media(
        PlayerMedia(uri="http://announcement", media_type=MediaType.ANNOUNCEMENT)
    )


def _holds_nothing(replies: list[tuple[int, object]], version: float) -> None:
    """Assert replies are those of a speaker that holds no queue."""
    (window_status, window), version_reply, (context_status, context), time_played = replies
    assert window_status == 200
    assert cast("dict[str, object]", window)["items"] == []
    assert cast("dict[str, object]", window)["includesBeginningOfQueue"] is True
    assert cast("dict[str, object]", window)["includesEndOfQueue"] is True
    assert version_reply == (200, {"contextVersion": "1", "queueVersion": str(version)})
    assert context_status == 200
    assert cast("dict[str, dict[str, dict[str, str]]]", context)["container"]["id"]["objectId"] == (
        "mass:unknown"
    )
    assert time_played == (204, None)


@pytest.mark.parametrize("queue", ["a speaker's own", "a sync group's"])
@pytest.mark.parametrize("release", RELEASES)
async def test_the_path_of_a_queue_the_speaker_let_go_answers_as_holding_nothing(
    monkeypatch: pytest.MonkeyPatch, queue: str, release: str
) -> None:
    """Test a queue's path answers as the speaker's own path does once the speaker let it go."""
    speaker, players = _make_speaker()
    cloud_queue = _serve(monkeypatch, speaker)
    cloud_queue_url = await _load_queue(speaker, players, queue)

    await _let_go(speaker, release)

    replies = await _replies(cloud_queue, _path_of(cloud_queue_url))
    _holds_nothing(replies, speaker.cloud_queue_version)
    assert replies == await _replies(cloud_queue, speaker.protocol_id)


@pytest.mark.parametrize("accepted", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("queue", ["a speaker's own", "a sync group's"])
@pytest.mark.parametrize("load", ["the same queue", "another queue", "a stream item"])
async def test_the_path_of_the_load_before_is_answered_from_what_the_speaker_holds(
    monkeypatch: pytest.MonkeyPatch, queue: str, load: str, accepted: bool
) -> None:
    """
    Test a read under the path of the last load, while the next is loaded, gets the next load.

    It is answered as the speaker's own path is, before and after the speaker accepted the
    load (its session), and a report on the item of the last load moves nothing.
    """
    speaker, players = _make_speaker()
    cloud_queue = _serve(monkeypatch, speaker)
    cloud_queue_url = await _load_queue(speaker, players, queue)
    _with_another_queue(speaker)
    speaker.update_elapsed_time = MagicMock()  # type: ignore[method-assign]
    read: list[tuple[list[tuple[int, object]], list[tuple[int, object]]]] = []

    async def _read_both_paths(*_args: object, **_kwargs: object) -> None:
        old_path = await _replies(cloud_queue, _path_of(cloud_queue_url), STALE_REPORT)
        read.append((old_path, await _replies(cloud_queue, speaker.protocol_id, STALE_REPORT)))

    if accepted:
        _loads_into_a_session(_group(speaker), _read_both_paths)
    else:
        _loads_into_a_session(_group(speaker), on_setup=_read_both_paths)
    if load == "a stream item":
        await _load(speaker, _live_source())
        item_ids = ["stream@2"]
        stream_urls = ["source-session/line_in/None/sonos_player.flac"]
        context_id = "mass:unknown"
    else:
        # the queue's own player, or one the speaker does not play for
        queue_id, renderer_id, items = (
            (QUEUE_ID, QUEUE_ID, [f"track{i}" for i in range(3)])
            if load == "the same queue"
            else (OTHER_QUEUE_ID, "sonos_player", ["other0", "other1"])
        )
        media = _queue_media(queue_id)
        media.queue_item_id = items[0]
        media.queue_session_id = "session2"
        await _load(speaker, media)
        item_ids = [f"{item}@2" for item in items]
        session_id = "session2" if accepted else "session"
        stream_urls = [f"{session_id}/{queue_id}/{i}/{renderer_id}.flac" for i in range(len(items))]
        context_id = f"mass:{queue_id}"

    [(old_path, own_path)] = read
    assert old_path == own_path
    (window_status, window), version, (_, context), time_played = old_path
    assert window_status == 200
    items_read = cast("dict[str, list[dict[str, Any]]]", window)["items"]
    assert [item["id"] for item in items_read] == item_ids
    assert [item["track"]["mediaUrl"] for item in items_read] == stream_urls
    assert cast("dict[str, Any]", context)["container"]["id"]["objectId"] == context_id
    assert version == (
        200,
        {"contextVersion": "1", "queueVersion": str(speaker.cloud_queue_version)},
    )
    assert time_played == (204, None)
    speaker.update_elapsed_time.assert_not_called()


@pytest.mark.parametrize("queue", ["a speaker's own", "a sync group's"])
async def test_a_report_on_a_reloaded_track_moves_the_time_only_under_the_reload(
    monkeypatch: pytest.MonkeyPatch, queue: str
) -> None:
    """
    Test a report on the track a speaker plays again after a reload of it, on both paths.

    The report under the id of the reload moves the time, the one under the id of the load
    before does not.
    """
    speaker, players = _make_speaker()
    cloud_queue = _serve(monkeypatch, speaker)
    cloud_queue_url = await _load_queue(speaker, players, queue)
    await _load(speaker, _queue_media())
    # the speaker reports the reloaded track as the one it plays
    speaker._attr_current_media = PlayerMedia(uri="track0", queue_item_id="track0")
    speaker.update_elapsed_time = MagicMock()  # type: ignore[method-assign]

    for path in (_path_of(cloud_queue_url), speaker.protocol_id):
        await _replies(cloud_queue, path, STALE_REPORT)
        speaker.update_elapsed_time.assert_not_called()
        await _replies(cloud_queue, path, RELOADED_REPORT)
        speaker.update_elapsed_time.assert_called_once_with(5.0)
        speaker.update_elapsed_time.reset_mock()


@pytest.mark.parametrize("queue", ["a speaker's own", "a sync group's"])
async def test_an_announcement_over_a_queue_is_answered_on_both_paths(
    monkeypatch: pytest.MonkeyPatch, queue: str
) -> None:
    """Test the queue's path and the speaker's path answer alike while an announcement plays."""
    speaker, players = _make_speaker()
    cloud_queue = _serve(monkeypatch, speaker)
    cloud_queue_url = await _load_queue(speaker, players, queue)

    await _announce(speaker)

    replies = await _replies(cloud_queue, _path_of(cloud_queue_url))
    assert replies == await _replies(cloud_queue, speaker.protocol_id)
    (window_status, window), version, (_, context), time_played = replies
    assert window_status == 200
    assert [
        (item["id"], item["track"]["mediaUrl"])
        for item in cast("dict[str, list[dict[str, Any]]]", window)["items"]
    ] == [("announcement@2", "http://announcement")]
    assert cast("dict[str, Any]", context)["container"]["id"]["objectId"] == f"mass:{QUEUE_ID}"
    assert version == (
        200,
        {"contextVersion": "1", "queueVersion": str(speaker.cloud_queue_version)},
    )
    assert time_played == (204, None)


async def test_a_queue_resumed_after_an_announcement_is_read_under_the_same_path() -> None:
    """Test a queue stopped for an announcement and resumed after it gets the url it had."""
    speaker, players = _make_speaker()
    cloud_queue_url = await _load_queue(speaker, players, "a speaker's own")
    await _let_go(speaker, "a stop")
    await _announce(speaker)

    resumed_url, _ = await _load(speaker, _queue_media())

    assert resumed_url == cloud_queue_url


@pytest.mark.parametrize(
    "then",
    [
        "the same queue",
        "another queue",
        "a failed load",
        "a stream item",
        "an announcement",
        *RELEASES,
    ],
)
async def test_the_tag_a_load_mints_stays_with_the_speaker(then: str) -> None:
    """Test a speaker keeps the tag of its first load whatever it plays or stops next."""
    speaker, players = _make_speaker()
    cloud_queue_url = await _load_queue(speaker, players, "a speaker's own")
    tag = speaker.cloud_queue_path_tag
    assert tag is not None
    assert cloud_queue_url == _queue_url(speaker)

    if then == "the same queue":
        assert (await _load(speaker, _queue_media()))[0] == cloud_queue_url
    elif then == "another queue":
        cloud_queue_url, _ = await _load(speaker, _queue_media(OTHER_QUEUE_ID))
        assert cloud_queue_url == f"{BASE_URL}/sonos_queue/{OTHER_QUEUE_ID}/{tag}/v2.3/"
    elif then == "a failed load":
        _group(speaker).play_cloud_queue.side_effect = RuntimeError("no answer")
        with pytest.raises(RuntimeError):
            await _load(speaker, _queue_media(OTHER_QUEUE_ID))
    elif then == "a stream item":
        await speaker._play_stream_item(
            PlayerMedia(uri="http://source/live", media_type=MediaType.AUDIO_SOURCE)
        )
    elif then == "an announcement":
        await _announce(speaker)
    else:
        await _let_go(speaker, then)

    assert speaker.cloud_queue_path_tag == tag


@pytest.mark.parametrize(
    ("held", "enqueued", "refreshes"),
    [
        (QUEUE_ID, QUEUE_ID, True),
        (QUEUE_ID, OTHER_QUEUE_ID, False),
        (None, QUEUE_ID, False),
        (None, None, False),
    ],
    ids=["the queue it holds", "another queue", "a queue while it holds none", "no queue"],
)
async def test_only_an_item_of_the_queue_the_speaker_holds_is_enqueued(
    held: str | None, enqueued: str | None, refreshes: bool
) -> None:
    """Test the next item of another queue, or of none, leaves the loaded cloud queue alone."""
    speaker, _ = _make_player([])
    speaker.cloud_queue_id = held
    speaker.refresh_cloud_queue = AsyncMock()  # type: ignore[method-assign]

    await speaker.enqueue_next_media(
        PlayerMedia(
            uri="library://track/2",
            media_type=MediaType.TRACK,
            source_id=enqueued,
            queue_item_id="track1",
            queue_session_id="next_session",
        )
    )

    assert speaker.refresh_cloud_queue.await_count == int(refreshes)
    assert speaker._loaded_session_id == ("next_session" if refreshes else "session")
    assert speaker.cloud_queue_id == held


async def test_after_a_restart_only_the_path_of_a_speaker_itself_is_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test the paths of a load from before a restart are refused, the speaker's own is not."""
    speaker, _ = _make_player([])
    speaker.cloud_queue_id = None
    cloud_queue = _serve(monkeypatch, speaker)

    for path in (f"{QUEUE_ID}/1ead0000", QUEUE_ID):
        assert [status for status, _ in await _replies(cloud_queue, path)] == [501] * 4
    _holds_nothing(await _replies(cloud_queue, speaker.protocol_id), speaker.cloud_queue_version)
