"""
Tests for the player a play is logged under.

The server reports the plays of a queue with the id of that queue. The playlog and the play
history name the player the queue belongs to, as they did when a queue had the id of its player.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from music_assistant_models.media_items import Artist, ProviderMapping, Track
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import DB_TABLE_MEDIA_PROGRESS, DB_TABLE_PLAY_HISTORY
from tests.scenarios.harness import Scenario

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncGenerator

    from music_assistant.mass import MusicAssistant

PLAYER_ID = "kitchen"
# the queue of the kitchen player, which has an id of its own
QUEUE_ID = "queue_of_kitchen"
OTHER_PLAYER_ID = "bedroom"


@pytest.fixture
def bound_queue(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Give the queue of the kitchen player an id that differs from the player's.

    :param mass: The server whose queue controller binds the ids.
    :param monkeypatch: Restores the binding after the test.
    """
    monkeypatch.setattr(
        mass.player_queues,
        "player_id_for",
        lambda queue_id: PLAYER_ID if queue_id == QUEUE_ID else queue_id,
    )


@pytest.fixture
async def scenario(tmp_path: pathlib.Path) -> AsyncGenerator[Scenario]:
    """
    Boot a real server with one player.

    :param tmp_path: Temporary directory for the server's storage.
    """
    scenario = Scenario(tmp_path)
    try:
        await scenario.start()
        sonos = await scenario.add_provider("sonos")
        await scenario.register(sonos.protocol("sonos_kitchen", "Kitchen"))
        yield scenario
    finally:
        await scenario.close()


@pytest.mark.usefixtures("bound_queue")
async def test_play_of_a_queue_is_logged_under_its_player(mass: MusicAssistant) -> None:
    """A completed play reported for a queue is logged, with its history, under the player."""
    user = await mass.webserver.auth.create_user("queueplayer")
    artist = await mass.music.artists.add_item_to_library(
        Artist(item_id="0", provider="library", name="Artist", provider_mappings=_library())
    )
    track = await _library_track(mass, "Track", artist)

    await mass.music.mark_item_played(
        track, fully_played=True, queue_id=QUEUE_ID, userid=user.user_id
    )

    assert await _logged_queue_ids(mass, DB_TABLE_MEDIA_PROGRESS, user.user_id) == {
        ("track", track.item_id): PLAYER_ID,
        ("artist", artist.item_id): PLAYER_ID,
    }
    assert await _logged_queue_ids(mass, DB_TABLE_PLAY_HISTORY, user.user_id) == {
        ("track", track.item_id): PLAYER_ID
    }


@pytest.mark.usefixtures("bound_queue")
async def test_play_without_a_queue_is_logged_without_one(mass: MusicAssistant) -> None:
    """A play that no queue made, such as one a provider synced, names no player."""
    user = await mass.webserver.auth.create_user("noqueue")

    await mass.music.mark_item_played(_track("synced"), fully_played=False, userid=user.user_id)

    assert await _logged_queue_ids(mass, DB_TABLE_MEDIA_PROGRESS, user.user_id) == {
        ("track", "track_synced"): None
    }


@pytest.mark.usefixtures("bound_queue")
@pytest.mark.parametrize("asked_for", [QUEUE_ID, PLAYER_ID])
async def test_recently_played_items_of_a_queue_are_the_plays_of_its_player(
    mass: MusicAssistant, asked_for: str
) -> None:
    """The plays of a queue are found by the id of the queue and by the id of its player."""
    user = await mass.webserver.auth.create_user("recentqueue")
    artist = await mass.music.artists.add_item_to_library(
        Artist(item_id="0", provider="library", name="Artist", provider_mappings=_library())
    )
    kitchen_track = await _library_track(mass, "kitchen", artist)
    bedroom_track = await _library_track(mass, "bedroom", artist)
    await mass.music.mark_item_played(kitchen_track, queue_id=QUEUE_ID, userid=user.user_id)
    await mass.music.mark_item_played(bedroom_track, queue_id=OTHER_PLAYER_ID, userid=user.user_id)

    items = await mass.music.recently_played(queue_id=asked_for, userid=user.user_id)

    assert [item.item_id for item in items] == [kitchen_track.item_id]


async def test_play_of_the_queue_of_a_registered_player_is_logged_under_the_player(
    scenario: Scenario,
) -> None:
    """A play reported with the id of a player's queue is logged under the player itself."""
    mass = scenario.mass
    player_id = scenario.player_of(scenario.protocol("sonos_kitchen"))
    assert player_id is not None
    user = await mass.webserver.auth.create_user("registeredqueue")

    await mass.music.mark_item_played(
        _track("registered"),
        fully_played=True,
        queue_id=mass.player_queues.queue_id_for(player_id),
        userid=user.user_id,
    )

    assert await _logged_queue_ids(mass, DB_TABLE_MEDIA_PROGRESS, user.user_id) == {
        ("track", "track_registered"): player_id
    }
    assert await _logged_queue_ids(mass, DB_TABLE_PLAY_HISTORY, user.user_id) == {
        ("track", "track_registered"): player_id
    }


async def _logged_queue_ids(
    mass: MusicAssistant, table: str, userid: str
) -> dict[tuple[str, str], str | None]:
    """
    Return the queue id each row of a playlog table holds for a user, by media type and item id.

    :param mass: The server whose library to read.
    :param table: The playlog or the play history.
    :param userid: The user whose rows to read.
    """
    rows = await mass.music.database.get_rows(table, {"userid": userid})
    return {(row["media_type"], row["item_id"]): row["queue_id"] for row in rows}


async def _library_track(mass: MusicAssistant, name: str, *artists: Artist) -> Track:
    """
    Add a track to the library and return it.

    :param mass: The server whose library to add it to.
    :param name: The name of the track.
    :param artists: The artists of the track.
    """
    return await mass.music.tracks.add_item_to_library(
        Track(
            item_id="0",
            provider="library",
            name=name,
            provider_mappings=_library(),
            artists=UniqueList(artists),
            duration=200,
        )
    )


def _library() -> set[ProviderMapping]:
    """Return the provider mapping of an item that is only in the library."""
    return {
        ProviderMapping(
            item_id=uuid4().hex,
            provider_domain="library",
            provider_instance="library",
            in_library=True,
        )
    }


def _track(name: str) -> Track:
    """
    Return a track of a music provider that the server does not need to load.

    :param name: What makes the track unique.
    """
    return Track(
        item_id=f"track_{name}",
        provider="test_prov",
        name=f"Track {name}",
        provider_mappings={
            ProviderMapping(
                item_id=f"track_{name}", provider_domain="test_prov", provider_instance="test_prov"
            )
        },
        duration=200,
    )
