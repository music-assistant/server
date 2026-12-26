"""What a speaker is told about the songs of a Music Quiz while people guess them."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

from music_assistant_models.enums import PlaybackState, PlayerFeature, ProviderType

from music_assistant.constants import MASS_LOGO_ONLINE
from music_assistant.providers.music_quiz import MusicQuizPlugin
from music_assistant.providers.music_quiz.models import MusicQuizGame

from .harness import MUSIC_PROVIDER, TEST_TRACK_URI
from .test_grouping import _player_id, _speakers, _state

if TYPE_CHECKING:
    import pytest
    from music_assistant_models.player import PlayerMedia

    from .harness import FakeProtocol, Scenario

NEXT_TRACK_URI = f"{MUSIC_PROVIDER}://track/0_0_1"
HIDDEN = ("Music Quiz", None, None, MASS_LOGO_ONLINE)


def _shown(media: PlayerMedia | None) -> tuple[str | None, str | None, str | None, str | None]:
    """Return what a display shows of the media."""
    assert media is not None
    return media.title, media.artist or None, media.album or None, media.image_url


def _handed_over(speaker: FakeProtocol, command: str) -> list[PlayerMedia]:
    """Return the media a speaker got with a command."""
    return [args[0] for name, *args in speaker.commands if name == command]


async def _quiz(
    scenario: Scenario, player_id: str, monkeypatch: pytest.MonkeyPatch
) -> MusicQuizPlugin:
    """
    Return a Music Quiz without a name that plays on a player.

    :param scenario: The running scenario.
    :param player_id: The player it plays on.
    :param monkeypatch: Loads the quiz for the duration of the test.
    """
    await scenario.mass.config._create_provider_instance(MUSIC_PROVIDER, {})
    manifest = MagicMock(domain="music_quiz", type=ProviderType.PLUGIN)
    config = MagicMock(instance_id="music_quiz")
    config.get_value.return_value = "GLOBAL"
    quiz = MusicQuizPlugin(scenario.mass, manifest, config, set())
    quiz._game = cast("MusicQuizGame", SimpleNamespace(config=SimpleNamespace(name=None)))
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    session = MagicMock(player_id=player_id, queue_id=queue_id)
    quiz._playback_session = session
    quiz._prepare_session_for_playback = AsyncMock(  # type: ignore[method-assign]
        return_value=session
    )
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
    _, (kitchen,) = await _speakers(scenario, "Kitchen")
    await scenario.report(
        kitchen, supported_features={*kitchen.supported_features, PlayerFeature.ENQUEUE}
    )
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
    _, (kitchen,) = await _speakers(scenario, "Kitchen")
    quiz = await _quiz(scenario, _player_id(scenario, kitchen), monkeypatch)

    await (await scenario.command(quiz._play_track(TEST_TRACK_URI, hidden=False)))

    (played,) = _handed_over(kitchen, "play_media")
    assert played.title != "Music Quiz"
    assert played.artist
