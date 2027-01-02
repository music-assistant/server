"""What a speaker plays and is told about the songs of a Music Quiz."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

from music_assistant_models.enums import PlaybackState, PlayerFeature, ProviderType

from music_assistant.constants import CONF_PLAYBACK_METHOD, MASS_LOGO_ONLINE, PlaybackMethod
from music_assistant.providers.music_quiz import MusicQuizPlugin
from music_assistant.providers.music_quiz.models import MusicQuizGame
from music_assistant.providers.music_quiz.quiz_types.trivia import (
    TriviaGeneration,
    TriviaQuizType,
)

from .harness import MUSIC_PROVIDER, TEST_TRACK_URI
from .test_grouping import _player_id, _speakers, _state

if TYPE_CHECKING:
    import pytest
    from music_assistant_models.player import PlayerMedia

    from .harness import FakeProtocol, Scenario

NEXT_TRACK_URI = f"{MUSIC_PROVIDER}://track/0_0_1"
OWN_TRACK_URI = f"{MUSIC_PROVIDER}://track/1_0_0"
HIDDEN = ("Music Quiz", None, None, MASS_LOGO_ONLINE)


def _shown(media: PlayerMedia | None) -> tuple[str | None, str | None, str | None, str | None]:
    """Return what a display shows of the media."""
    assert media is not None
    return media.title, media.artist or None, media.album or None, media.image_url


def _handed_over(speaker: FakeProtocol, command: str) -> list[PlayerMedia]:
    """Return the media a speaker got with a command."""
    return [args[0] for name, *args in speaker.commands if name == command]


async def _kitchen(
    scenario: Scenario, method: PlaybackMethod = PlaybackMethod.TRACK_BY_TRACK
) -> FakeProtocol:
    """
    Return a speaker that gets a stream per song, and so is told which song it plays.

    :param scenario: The running scenario.
    :param method: How it plays a queue: track by track or with the player queue.
    """
    _, (kitchen,) = await _speakers(scenario, "Kitchen")
    if method == PlaybackMethod.PLAYER_QUEUE:
        await scenario.report(
            kitchen, supported_features={*kitchen.supported_features, PlayerFeature.ENQUEUE}
        )
    scenario.mass.config.set_protocol_value(kitchen.protocol_id, CONF_PLAYBACK_METHOD, method.value)
    return kitchen


async def _quiz(
    scenario: Scenario, player_id: str, monkeypatch: pytest.MonkeyPatch
) -> MusicQuizPlugin:
    """
    Return a Music Quiz without a name that plays on a player.

    :param scenario: The running scenario.
    :param player_id: The player it plays on.
    :param monkeypatch: Loads the quiz for the duration of the test.
    """
    quiz = await _loaded_quiz(scenario, monkeypatch)
    quiz._game = cast("MusicQuizGame", SimpleNamespace(config=SimpleNamespace(name=None)))
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    session = MagicMock(player_id=player_id, queue_id=queue_id)
    quiz._playback_session = session
    quiz._prepare_session_for_playback = AsyncMock(  # type: ignore[method-assign]
        return_value=session
    )
    return quiz


async def _loaded_quiz(scenario: Scenario, monkeypatch: pytest.MonkeyPatch) -> MusicQuizPlugin:
    """
    Return a Music Quiz without a game.

    :param scenario: The running scenario.
    :param monkeypatch: Loads the quiz for the duration of the test.
    """
    if scenario.mass.get_provider(MUSIC_PROVIDER) is None:
        await scenario.mass.config._create_provider_instance(MUSIC_PROVIDER, {})
    manifest = MagicMock(domain="music_quiz", type=ProviderType.PLUGIN)
    config = MagicMock(instance_id="music_quiz")
    config.get_value.return_value = "GLOBAL"
    quiz = MusicQuizPlugin(scenario.mass, manifest, config, set())
    quiz.initialized.set()
    monkeypatch.setitem(scenario.mass._providers, quiz.instance_id, quiz)
    # the colors of the logo would be read from the internet
    monkeypatch.setattr(
        scenario.mass.players, "_schedule_palette_fetch", lambda *_args, **_kwargs: None
    )
    return quiz


async def test_a_song_is_hidden_from_the_speaker_until_it_is_shown(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker starts a song hidden, is told what it is at the reveal and gets the next hidden."""
    kitchen = await _kitchen(scenario, PlaybackMethod.PLAYER_QUEUE)
    player_id = _player_id(scenario, kitchen)
    quiz = await _quiz(scenario, player_id, monkeypatch)
    queues = scenario.mass.player_queues
    queue_id = queues.queue_id_for(player_id)

    await (await scenario.command(quiz._play_track(TEST_TRACK_URI)))

    (played,) = _handed_over(kitchen, "play_media")
    assert _shown(played) == HIDDEN
    state = _state(scenario, player_id)
    assert state.playback_state == PlaybackState.PLAYING
    assert _shown(state.current_media) == HIDDEN
    assert state.current_media is not None
    hidden_media = state.current_media

    await (await scenario.command(quiz._enqueue_track(NEXT_TRACK_URI)))
    await scenario.idle()
    first, second = queues.items(queue_id)
    assert _handed_over(kitchen, "enqueue_next_media")
    assert first.queue_item_id == quiz._quiz_item_id

    with patch.object(kitchen, "on_player_media_updated") as media_updated:
        queues.set_shown_as(queue_id, first.queue_item_id, None)
        await scenario.idle()
        media_updated.assert_called_once_with()

    revealed = _state(scenario, player_id).current_media
    assert revealed is not None
    assert first.media_item is not None
    assert revealed.title == first.media_item.name
    assert revealed.artist
    assert revealed.album
    assert revealed.image_url != MASS_LOGO_ONLINE
    assert (revealed.uri, revealed.duration) == (hidden_media.uri, hidden_media.duration)
    # the song of the next round stays hidden
    assert _shown(await queues.player_media_from_queue_item(second)) == HIDDEN
    assert all(_shown(media) == HIDDEN for media in _handed_over(kitchen, "enqueue_next_media"))


async def test_the_song_of_a_trivia_reveal_is_shown(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A song that plays as part of the answer starts under its own title."""
    kitchen = await _kitchen(scenario)
    quiz = await _quiz(scenario, _player_id(scenario, kitchen), monkeypatch)

    await (await scenario.command(quiz._play_track(TEST_TRACK_URI, hidden=False)))

    (played,) = _handed_over(kitchen, "play_media")
    assert played.title != "Music Quiz"
    assert played.artist


async def test_the_music_of_a_trivia_game_plays_on_under_the_questions(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A random song opens the game, an answer's song plays until the next, the end is silent."""
    kitchen = await _kitchen(scenario)
    player_id = _player_id(scenario, kitchen)
    queues = scenario.mass.player_queues
    await scenario.play(player_id, OWN_TRACK_URI)
    kitchen.commands.clear()
    quiz, game = await _trivia_game(scenario, player_id, monkeypatch)

    await (await scenario.command(quiz.start_game()))
    (opening,) = _handed_over(kitchen, "play_media")
    assert _state(scenario, player_id).playback_state == PlaybackState.PLAYING
    first_answer = await _track_title(scenario, game.rounds[0].track_uri)
    # a later question may be about it
    assert _shown(opening) == HIDDEN
    (opening_item,) = queues.items(queues.queue_id_for(player_id))
    assert opening_item.uri not in (OWN_TRACK_URI, game.rounds[0].track_uri)

    await (await scenario.command(quiz.reveal()))
    question = await (await scenario.command(quiz.next_round()))
    await scenario.idle()
    assert question["phase"] == "answering"
    assert [media.title for media in _handed_over(kitchen, "play_media")] == [
        "Music Quiz",
        first_answer,
    ]
    state = _state(scenario, player_id)
    assert state.playback_state == PlaybackState.PLAYING
    assert state.current_media is not None
    assert state.current_media.title == first_answer
    assert not [name for name, *_ in kitchen.commands if name == "stop"]

    await (await scenario.command(quiz.reveal()))
    second_answer = await _track_title(scenario, game.rounds[1].track_uri)
    assert _handed_over(kitchen, "play_media")[-1].title == second_answer
    result = await (await scenario.command(quiz.next_round()))
    await scenario.idle()

    assert result["phase"] == "finished"
    assert len(_handed_over(kitchen, "play_media")) == 3
    assert _state(scenario, player_id).playback_state == PlaybackState.IDLE
    # the player has the queue of before the game back
    assert [item.uri for item in queues.items(queues.queue_id_for(player_id))] == [OWN_TRACK_URI]


async def test_a_trivia_song_that_starts_late_plays_under_the_next_question(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow speaker holds up no question, and only plays the song of the last reveal."""
    kitchen = await _kitchen(scenario)
    player_id = _player_id(scenario, kitchen)
    quiz, game = await _trivia_game(scenario, player_id, monkeypatch)
    asked_for: list[str | None] = []
    loaded = asyncio.Event()
    play_media = kitchen.play_media

    async def _play_media_slowly(media: PlayerMedia) -> None:
        asked_for.append(media.title)
        await loaded.wait()
        await play_media(media)

    monkeypatch.setattr(kitchen, "play_media", _play_media_slowly)

    question = await (await scenario.command(quiz.start_game()))
    assert question["phase"] == "answering"
    await (await scenario.command(quiz.reveal()))
    question = await (await scenario.command(quiz.next_round()))
    assert question["phase"] == "answering"
    first_answer = await _track_title(scenario, game.rounds[0].track_uri)
    assert len(asked_for) == 2
    assert asked_for[1] == first_answer
    assert _handed_over(kitchen, "play_media") == []

    loaded.set()
    await scenario.idle()
    assert [media.title for media in _handed_over(kitchen, "play_media")] == [first_answer]
    assert _state(scenario, player_id).playback_state == PlaybackState.PLAYING
    assert not [name for name, *_ in kitchen.commands if name == "stop"]

    await (await scenario.command(quiz.reset()))
    await scenario.idle()
    assert _state(scenario, player_id).playback_state == PlaybackState.IDLE


async def _trivia_game(
    scenario: Scenario, player_id: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[MusicQuizPlugin, MusicQuizGame]:
    """
    Return a Music Quiz with a Trivia game of two rounds in its lobby.

    :param scenario: The running scenario.
    :param player_id: The player it plays on.
    :param monkeypatch: Loads the quiz for the duration of the test.
    """
    quiz = await _loaded_quiz(scenario, monkeypatch)
    monkeypatch.setattr(quiz, "_get_join_url", AsyncMock(return_value="http://ma/join"))
    monkeypatch.setattr(TriviaQuizType, "_require_ai_engine", AsyncMock())
    # the release year of a song would be read from the internet
    monkeypatch.setattr(
        TriviaQuizType,
        "_musicbrainz_dated_track",
        AsyncMock(side_effect=lambda track: (track, None)),
    )
    monkeypatch.setattr(
        TriviaQuizType,
        "_generate_question",
        AsyncMock(return_value=TriviaGeneration("Question?", ("Abba", "Moby", "Prince"))),
    )
    await (
        await scenario.command(
            quiz.create_game(
                quiz_type="trivia",
                round_count=2,
                source_uris=[f"{MUSIC_PROVIDER}://album/0_0"],
                playback_mode="venue",
                venue_player_id=player_id,
            )
        )
    )
    game = quiz._game
    assert game is not None
    return quiz, game


async def _track_title(scenario: Scenario, uri: str | None) -> str:
    """Return the title of the track a round is about."""
    assert uri is not None
    return (await scenario.mass.music.get_item_by_uri(uri)).name
