"""Tests for the party plugin."""

from __future__ import annotations

import asyncio
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.auth import Scope, User, UserRole
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import (
    ConfigEntryType,
    MediaType,
    PlaybackState,
    ProviderType,
)
from music_assistant_models.errors import (
    ActionUnavailable,
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
)

from music_assistant.controllers.config import ConfigController
from music_assistant.controllers.webserver.helpers.auth_middleware import user_auth_context
from music_assistant.helpers.shared_playback import SharedPlaybackMode
from music_assistant.providers.party import (
    CONF_ENABLE_ADD_QUEUE,
    CONF_ENABLE_BOOST,
    CONF_ENABLE_GUEST_ACCESS,
    CONF_ENABLE_SKIP_SONG,
    CONF_PARTY_DURATION,
    CONF_PARTY_MODE,
    CONF_PARTY_PLAYER,
    CONF_PARTY_PLAYER_AUTO,
    CONF_PARTY_SKIP_VOTES_REQUIRED,
    CONF_PREVENT_DUPLICATE_TRACKS,
    PartyPlugin,
)
from tests.common import bind_queue_id, use_queue_id_binding


def _create_party_plugin() -> PartyPlugin:
    """Create a minimally configured party plugin for unit tests."""
    plugin = PartyPlugin.__new__(PartyPlugin)
    plugin.mass = MagicMock()
    plugin.mass.music = MagicMock()
    plugin.mass.player_queues = MagicMock()
    use_queue_id_binding(plugin.mass.player_queues)
    plugin.logger = MagicMock()
    plugin.config = MagicMock()
    plugin._queue_lock = asyncio.Lock()
    plugin._session = None
    plugin._session_lock = asyncio.Lock()
    plugin.get_party_player = AsyncMock(return_value="party_queue")  # type: ignore[method-assign]
    config_values = {
        CONF_ENABLE_GUEST_ACCESS: True,
        CONF_ENABLE_BOOST: True,
        CONF_ENABLE_ADD_QUEUE: True,
        CONF_PREVENT_DUPLICATE_TRACKS: True,
        CONF_PARTY_DURATION: 8,
    }
    plugin.config.get_value.side_effect = config_values.__getitem__
    return plugin


@pytest.mark.asyncio
async def test_add_to_queue_rechecks_duplicates_during_priority_insert() -> None:
    """Reject a duplicate that appears after the initial queue lookup."""
    plugin = _create_party_plugin()
    player_queues = cast("MagicMock", plugin.mass.player_queues)
    music = cast("MagicMock", plugin.mass.music)
    uri = "spotify://track/123"

    queue = MagicMock()
    queue.state = PlaybackState.PLAYING
    queue.current_index = 0
    queue.index_in_buffer = 0
    player_queues.get.return_value = queue
    player_queues.items.return_value = []
    player_queues.load = AsyncMock()

    async def mutate_queue_during_resolve(_uri: str) -> MagicMock:
        media_item = MagicMock()
        media_item.media_type = MediaType.TRACK
        player_queues.items.return_value = [MagicMock(uri=uri, extra_attributes={})]
        return media_item

    music.get_item_by_uri = AsyncMock(side_effect=mutate_queue_during_resolve)
    queue_item = MagicMock()
    queue_item.extra_attributes = {}

    with (
        patch("music_assistant.providers.party.build_queue_item", return_value=queue_item),
        pytest.raises(InvalidDataError, match="already in the queue"),
    ):
        await plugin.add_to_queue(uri)

    player_queues.load.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", [PlaybackState.PLAYING, PlaybackState.IDLE], ids=["playing", "not_playing"]
)
@pytest.mark.parametrize("allow_explicit", [False, True], ids=["restricted", "allowed"])
async def test_add_to_queue_follows_the_explicit_setting_of_the_member(
    state: PlaybackState, allow_explicit: bool
) -> None:
    """A member kept from explicit content can not add an explicit track to the party queue."""
    plugin = _create_party_plugin()
    player_queues = cast("MagicMock", plugin.mass.player_queues)
    music = cast("MagicMock", plugin.mass.music)
    queue = MagicMock(state=state, current_index=0, index_in_buffer=0)
    player_queues.get.return_value = queue
    player_queues.items.return_value = []
    player_queues.load = AsyncMock()
    player_queues.play_index = AsyncMock()
    explicit_track = MagicMock(media_type=MediaType.TRACK)
    explicit_track.name = "Explicit song"
    explicit_track.metadata.explicit = True
    music.get_item_by_uri = AsyncMock(return_value=explicit_track)
    member = User(user_id="kid", username="kid", role=UserRole.USER, allow_explicit=allow_explicit)

    with (
        patch(
            "music_assistant.providers.party.build_queue_item",
            return_value=MagicMock(extra_attributes={}),
        ),
        user_auth_context(member),
    ):
        if allow_explicit:
            await plugin.add_to_queue("spotify://track/explicit")
        else:
            with pytest.raises(MediaNotFoundError):
                await plugin.add_to_queue("spotify://track/explicit")

    assert player_queues.load.await_count == (1 if allow_explicit else 0)


def _create_skip_vote_plugin(votes_required: int) -> tuple[PartyPlugin, MagicMock, MagicMock]:
    """Create a party plugin with a playing queue for skip vote tests."""
    plugin = PartyPlugin.__new__(PartyPlugin)
    plugin.mass = MagicMock()
    plugin.mass.player_queues = MagicMock()
    use_queue_id_binding(plugin.mass.player_queues)
    plugin.mass.player_queues.next = AsyncMock()
    plugin.logger = MagicMock()
    plugin.config = MagicMock()
    plugin.get_party_player = AsyncMock(return_value="party_queue")  # type: ignore[method-assign]
    config_values = {
        CONF_ENABLE_GUEST_ACCESS: True,
        CONF_ENABLE_SKIP_SONG: True,
        CONF_PARTY_SKIP_VOTES_REQUIRED: votes_required,
    }
    plugin.config.get_value.side_effect = config_values.__getitem__
    current_item = MagicMock(queue_item_id="item_1", extra_attributes={})
    queue = MagicMock(state=PlaybackState.PLAYING, current_item=current_item)
    plugin.mass.player_queues.get.return_value = queue

    async def play_next_track(_queue_id: str) -> None:
        queue.current_item = MagicMock(queue_item_id="item_next", extra_attributes={})

    plugin.mass.player_queues.next.side_effect = play_next_track
    return plugin, queue, current_item


def _vote_as(plugin: PartyPlugin, voter_id: str) -> None:
    """Make the next skip votes come from the given voter."""
    plugin._get_voter_id = AsyncMock(return_value=voter_id)  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_skip_with_single_vote_required_skips_immediately() -> None:
    """With the default of one vote, a single guest skips the current track."""
    plugin, _queue, _item = _create_skip_vote_plugin(votes_required=1)
    _vote_as(plugin, "token:a")

    result = await plugin.skip_current(queue_item_id="item_1")

    assert result["skipped"] is True
    cast("AsyncMock", plugin.mass.player_queues.next).assert_awaited_once_with("party_queue")


@pytest.mark.asyncio
async def test_skip_waits_for_required_distinct_votes() -> None:
    """The votes are stored on the item, and the track is skipped once enough guests voted."""
    plugin, _queue, current_item = _create_skip_vote_plugin(votes_required=2)
    next_track = cast("AsyncMock", plugin.mass.player_queues.next)
    signal_update = cast("MagicMock", plugin.mass.player_queues.signal_update)

    _vote_as(plugin, "token:a")
    first = await plugin.skip_current(queue_item_id="item_1")
    assert first["skipped"] is False
    assert first["vote_counted"] is True
    assert first["votes"] == 1
    assert current_item.extra_attributes["party_skip_voters"] == "token:a"
    assert current_item.extra_attributes["party_skip_votes"] == 1
    signal_update.assert_called_with("party_queue", items_changed=True)

    # the same guest voting again does not count
    repeat = await plugin.skip_current(queue_item_id="item_1")
    assert repeat["vote_counted"] is False
    assert repeat["votes"] == 1
    next_track.assert_not_awaited()

    _vote_as(plugin, "token:b")
    second = await plugin.skip_current(queue_item_id="item_1")
    assert second["skipped"] is True
    next_track.assert_awaited_once_with("party_queue")
    assert "party_skip_voters" not in current_item.extra_attributes
    assert "party_skip_votes" not in current_item.extra_attributes


@pytest.mark.asyncio
async def test_skip_votes_are_dropped_before_skipping() -> None:
    """The votes are gone before the skip, so a vote arriving meanwhile starts over."""
    plugin, queue, current_item = _create_skip_vote_plugin(votes_required=2)
    next_track = cast("AsyncMock", plugin.mass.player_queues.next)
    votes_during_skip: list[dict[str, object]] = []

    async def vote_while_skipping(_queue_id: str) -> None:
        # another guest votes on the same track while the skip is in progress
        _vote_as(plugin, "token:c")
        votes_during_skip.append(await plugin.skip_current(queue_item_id="item_1"))
        queue.current_item = MagicMock(queue_item_id="item_next", extra_attributes={})

    _vote_as(plugin, "token:a")
    await plugin.skip_current(queue_item_id="item_1")
    next_track.side_effect = vote_while_skipping
    _vote_as(plugin, "token:b")
    result = await plugin.skip_current(queue_item_id="item_1")

    assert result["skipped"] is True
    assert votes_during_skip[0]["votes"] == 1
    assert votes_during_skip[0]["skipped"] is False
    next_track.assert_awaited_once_with("party_queue")
    assert current_item.extra_attributes["party_skip_voters"] == "token:c"


@pytest.mark.asyncio
async def test_skip_votes_end_with_their_track() -> None:
    """Votes cast on a previous track do not count for the new one."""
    plugin, queue, _item = _create_skip_vote_plugin(votes_required=2)
    _vote_as(plugin, "token:a")
    await plugin.skip_current(queue_item_id="item_1")

    queue.current_item = MagicMock(queue_item_id="item_2", extra_attributes={})
    _vote_as(plugin, "token:b")
    result = await plugin.skip_current(queue_item_id="item_2")

    assert result["skipped"] is False
    assert result["votes"] == 1
    cast("AsyncMock", plugin.mass.player_queues.next).assert_not_awaited()


@pytest.mark.asyncio
async def test_skip_votes_stored_on_the_item_keep_counting() -> None:
    """Votes stored on the item, e.g. restored after a reload, keep counting."""
    plugin, _queue, current_item = _create_skip_vote_plugin(votes_required=2)
    current_item.extra_attributes.update(party_skip_voters="token:a", party_skip_votes=1)

    _vote_as(plugin, "token:a")
    repeat = await plugin.skip_current(queue_item_id="item_1")
    _vote_as(plugin, "token:b")
    result = await plugin.skip_current(queue_item_id="item_1")

    assert repeat["vote_counted"] is False
    assert result["skipped"] is True


@pytest.mark.asyncio
async def test_skip_vote_requires_player_access() -> None:
    """A caller without access to the party player cannot vote."""
    plugin, _queue, current_item = _create_skip_vote_plugin(votes_required=2)
    _vote_as(plugin, "token:a")

    with (
        patch("music_assistant.providers.party.get_current_user", return_value=MagicMock()),
        patch("music_assistant.providers.party.has_player_access", return_value=False),
        pytest.raises(InsufficientPermissions),
    ):
        await plugin.skip_current(queue_item_id="item_1")

    assert current_item.extra_attributes == {}


@pytest.mark.asyncio
async def test_skip_vote_needs_a_playing_track() -> None:
    """A vote is rejected when nothing is playing."""
    plugin, queue, _item = _create_skip_vote_plugin(votes_required=2)
    queue.state = PlaybackState.IDLE
    _vote_as(plugin, "token:a")

    with pytest.raises(InvalidDataError, match="Nothing is currently playing"):
        await plugin.skip_current(queue_item_id="item_1")


@pytest.mark.asyncio
async def test_skip_vote_for_track_no_longer_playing_is_not_counted() -> None:
    """A vote for the track the guest saw is not counted once another track plays."""
    plugin, _queue, current_item = _create_skip_vote_plugin(votes_required=1)
    _vote_as(plugin, "token:a")

    result = await plugin.skip_current(queue_item_id="item_0")

    assert result["song_changed"] is True
    assert result["skipped"] is False
    assert current_item.extra_attributes == {}
    cast("AsyncMock", plugin.mass.player_queues.next).assert_not_awaited()


@pytest.mark.asyncio
async def test_late_skip_votes_do_not_count_for_next_track() -> None:
    """Votes that arrive after their track was skipped do not count for the next track."""
    plugin, _queue, _item = _create_skip_vote_plugin(votes_required=3)
    next_track = cast("AsyncMock", plugin.mass.player_queues.next)

    # five guests vote on the first track, the third vote skips it
    results = []
    for guest in "abcde":
        _vote_as(plugin, f"token:{guest}")
        results.append(await plugin.skip_current(queue_item_id="item_1"))

    assert [result["skipped"] for result in results] == [False, False, True, False, False]
    assert [result["song_changed"] for result in results[3:]] == [True, True]
    next_track.assert_awaited_once_with("party_queue")

    # the next track starts without any of those votes
    _vote_as(plugin, "token:f")
    result = await plugin.skip_current(queue_item_id="item_next")
    assert result["votes"] == 1
    assert result["skipped"] is False


@pytest.mark.asyncio
async def test_skip_vote_without_item_counts_for_playing_track() -> None:
    """A vote that does not name a track counts for the one that is playing."""
    plugin, _queue, current_item = _create_skip_vote_plugin(votes_required=2)
    _vote_as(plugin, "token:a")

    result = await plugin.skip_current()

    assert result["vote_counted"] is True
    assert current_item.extra_attributes["party_skip_votes"] == 1


def _create_session_test_plugin(
    mode: str, guest_access: bool = True, player: str = CONF_PARTY_PLAYER_AUTO
) -> PartyPlugin:
    """Create a party plugin with a real get_party_player for session tests."""
    plugin = PartyPlugin.__new__(PartyPlugin)
    plugin.mass = MagicMock()
    use_queue_id_binding(plugin.mass.player_queues)
    plugin.logger = MagicMock()
    plugin.config = MagicMock()
    plugin._session = None
    plugin._session_lock = asyncio.Lock()
    config_values = {
        CONF_ENABLE_GUEST_ACCESS: guest_access,
        CONF_PARTY_MODE: mode,
        CONF_PARTY_PLAYER: player,
    }
    plugin.config.get_value.side_effect = config_values.__getitem__
    return plugin


def _queue(queue_id: str, state: PlaybackState, active: bool = True) -> MagicMock:
    queue = MagicMock()
    queue.queue_id = queue_id
    queue.state = state
    queue.active = active
    return queue


@pytest.mark.asyncio
async def test_get_party_player_remote_mode_returns_session_queue() -> None:
    """In remote mode the party player is the session's virtual player queue."""
    plugin = _create_session_test_plugin(SharedPlaybackMode.REMOTE.value)
    session = MagicMock()
    session.queue_id = "sendspin_virtual_party"
    plugin._get_session = AsyncMock(return_value=session)  # type: ignore[method-assign]

    assert await plugin.get_party_player() == "sendspin_virtual_party"


@pytest.mark.asyncio
async def test_get_party_player_remote_mode_no_session() -> None:
    """In remote mode without a session (sendspin missing) no queue is returned."""
    plugin = _create_session_test_plugin(SharedPlaybackMode.REMOTE.value)
    plugin._get_session = AsyncMock(return_value=None)  # type: ignore[method-assign]

    assert await plugin.get_party_player() is None


@pytest.mark.asyncio
async def test_get_party_player_remote_mode_needs_guest_access() -> None:
    """Remote mode plays on the guest session's player, so it needs guest access."""
    plugin = _create_session_test_plugin(SharedPlaybackMode.REMOTE.value, guest_access=False)

    assert await plugin.get_party_player() is None


@pytest.mark.asyncio
async def test_get_party_player_resolves_without_guest_access() -> None:
    """Auto-select works with guest access disabled: dashboards need a player to follow."""
    plugin = _create_session_test_plugin(SharedPlaybackMode.VENUE.value, guest_access=False)
    plugin.mass.player_queues = [  # type: ignore[assignment]
        _queue("idle", PlaybackState.IDLE),
        _queue("playing", PlaybackState.PLAYING),
    ]

    assert await plugin.get_party_player() == "playing"


@pytest.mark.asyncio
async def test_get_party_player_auto_select_prefers_playing_then_paused() -> None:
    """Auto-select order: playing queue, then paused, then any active queue."""
    plugin = _create_session_test_plugin(SharedPlaybackMode.VENUE.value)
    plugin.mass.player_queues = [  # type: ignore[assignment]
        _queue("inactive", PlaybackState.PLAYING, active=False),
        _queue("idle", PlaybackState.IDLE),
        _queue("paused", PlaybackState.PAUSED),
    ]

    assert await plugin.get_party_player() == "paused"


@pytest.mark.asyncio
async def test_configured_party_player_is_found_by_its_legacy_id() -> None:
    """A configured party player that answers to another id since it was stored plays by it."""
    plugin = _create_session_test_plugin(SharedPlaybackMode.VENUE.value, player="airplay_kitchen")
    legacy_ids = {"airplay_kitchen": "pl_kitchen"}
    cast("MagicMock", plugin.mass.players.resolve_player_id).side_effect = lambda player_id: (
        legacy_ids.get(player_id, player_id)
    )
    session = MagicMock()

    with patch(
        "music_assistant.providers.party.SharedPlaybackSession.create_venue",
        AsyncMock(return_value=session),
    ) as create_venue:
        assert await plugin.get_party_player() == "pl_kitchen"
        assert await plugin._get_session() is session

    create_venue.assert_awaited_once_with(plugin.mass, "pl_kitchen")


@pytest.mark.asyncio
async def test_listen_in_without_session_raises() -> None:
    """Listen-in is rejected when no session is available (venue auto mode)."""
    plugin = _create_session_test_plugin(SharedPlaybackMode.VENUE.value)
    plugin._get_or_create_session_locked = AsyncMock(return_value=None)  # type: ignore[method-assign]

    with (
        pytest.raises(InvalidDataError, match="not available"),
    ):
        await plugin.listen_in("web_player_1")


@pytest.mark.asyncio
async def test_listen_in_attaches_guest_player() -> None:
    """Listen-in attaches the guest's web player to the session."""
    plugin = _create_session_test_plugin(SharedPlaybackMode.REMOTE.value)
    session = MagicMock()
    session.queue_id = bind_queue_id(plugin.mass.player_queues, "sendspin_virtual_party")

    async def _assert_locked(_web_player_id: str) -> None:
        assert plugin._session_lock.locked()

    session.add_guest_listener = AsyncMock(side_effect=_assert_locked)
    plugin._get_or_create_session_locked = AsyncMock(return_value=session)  # type: ignore[method-assign]

    result = await plugin.listen_in("web_player_1")

    assert result == {"success": True, "queue_id": "sendspin_virtual_party"}
    session.add_guest_listener.assert_awaited_once_with("web_player_1")


@pytest.mark.asyncio
async def test_session_survives_an_outage_and_ends_when_its_player_is_gone() -> None:
    """A session outlives its player being unavailable and is closed once the player is gone."""
    plugin = _create_session_test_plugin(SharedPlaybackMode.VENUE.value)
    session = MagicMock()
    session.player_id = "venue_player"
    session.close = AsyncMock()
    plugin._session = session
    player = MagicMock()
    player.available = False
    get_player = cast("MagicMock", plugin.mass.players.get_player)
    get_player.return_value = player

    assert await plugin._get_session() is session
    session.close.assert_not_awaited()

    get_player.return_value = None
    assert await plugin._get_session() is None
    session.close.assert_awaited_once()


@pytest.mark.parametrize("mode", [SharedPlaybackMode.VENUE.value, SharedPlaybackMode.REMOTE.value])
@pytest.mark.asyncio
async def test_get_party_config_exposes_mode(mode: str) -> None:
    """get_party_config surfaces the configured playback mode to the guest frontend."""
    plugin = _create_party_plugin()
    cast("MagicMock", plugin.config.get_value).side_effect = {CONF_PARTY_MODE: mode}.get

    config = await plugin.get_party_config()

    assert config.mode == mode


@pytest.mark.asyncio
async def test_guest_readable_commands_use_guest_scope() -> None:
    """party/url and party/config stay on a guest-readable scope, never a host-only one."""
    plugin = _create_party_plugin()
    plugin._unregister_handles = []

    await plugin.loaded_in_mass()

    scopes = {
        call.args[0]: call.kwargs["required_scope"]
        for call in cast("MagicMock", plugin.mass.register_api_command).call_args_list
    }
    assert scopes["party/url"] == Scope.PROVIDERS_READ
    assert scopes["party/config"] == Scope.PROVIDERS_READ
    assert scopes["party/listen_in"] == Scope.PLAYERS_READ
    assert scopes["party/stop_listen_in"] == Scope.PLAYERS_READ
    assert scopes["party/can_listen_in"] == Scope.PLAYERS_READ


async def test_guest_queue_commands_use_the_queue_read_scope() -> None:
    """The guest queue actions are open to guests, who can not control queues."""
    plugin = _create_party_plugin()
    plugin._unregister_handles = []

    await plugin.loaded_in_mass()

    scopes = {
        call.args[0]: call.kwargs["required_scope"]
        for call in cast("MagicMock", plugin.mass.register_api_command).call_args_list
    }
    for command in ("party/add_to_queue", "party/boost_queue_item", "party/skip"):
        assert scopes[command] == Scope.QUEUES_READ


@pytest.mark.parametrize("expiry", [8, 48])
@pytest.mark.asyncio
async def test_get_party_url_passes_configured_expiry(expiry: int) -> None:
    """get_party_url passes the configured expiry through to the join code helper."""
    plugin = _create_party_plugin()
    cast("MagicMock", plugin.config.get_value).side_effect = {
        CONF_ENABLE_GUEST_ACCESS: True,
        CONF_PARTY_DURATION: expiry,
    }.get

    guest_user = MagicMock()
    with (
        patch(
            "music_assistant.providers.party.guest_access.get_or_create_guest_user",
            AsyncMock(return_value=guest_user),
        ),
        patch(
            "music_assistant.providers.party.guest_access.get_or_create_join_code",
            AsyncMock(return_value="abc123"),
        ) as mock_get_code,
        patch(
            "music_assistant.providers.party.guest_access.build_join_url",
            return_value="http://example/?join=abc123",
        ),
    ):
        url = await plugin.get_party_url()

    assert url == "http://example/?join=abc123"
    mock_get_code.assert_awaited_once()
    assert mock_get_code.call_args.kwargs["expires_in_hours"] == expiry


def _create_config_entries_plugin(*, guest_access_enabled: bool) -> PartyPlugin:
    """Create a party plugin for exercising get_config_entries/handle_config_action."""
    plugin = PartyPlugin.__new__(PartyPlugin)
    plugin.mass = MagicMock()
    plugin.mass.players.all_players.return_value = []
    plugin.config = MagicMock()
    # an empty (real) dict, so get_config_value falls through to config.get_value below
    # instead of taking the "typed entry present" branch a MagicMock would fake
    plugin.config.values = {}
    plugin.config.get_value.side_effect = {CONF_ENABLE_GUEST_ACCESS: guest_access_enabled}.get
    return plugin


@pytest.mark.parametrize("guest_access_enabled", [True, False])
@pytest.mark.asyncio
async def test_get_config_entries_guest_access_is_a_visible_toggle(
    guest_access_enabled: bool,
) -> None:
    """Guest access is a plain visible boolean; the two removed action buttons are gone."""
    plugin = _create_config_entries_plugin(guest_access_enabled=guest_access_enabled)

    entries = await plugin.get_config_entries()
    by_key = {entry.key: entry for entry in entries}

    toggle = by_key[CONF_ENABLE_GUEST_ACCESS]
    assert toggle.type == ConfigEntryType.BOOLEAN
    assert toggle.hidden is False
    assert toggle.immediate_apply is True
    assert "action_enable_guest_access" not in by_key
    assert "action_disable_guest_access" not in by_key
    # the two notes still toggle their visibility from the live guest_access_enabled value
    assert by_key["guest_disabled_note"].hidden is guest_access_enabled
    assert by_key["guest_enabled_note"].hidden is (not guest_access_enabled)


@pytest.mark.asyncio
async def test_handle_config_action_rejects_former_guest_access_actions() -> None:
    """With the buttons removed, their old action ids fall through to the base rejection."""
    plugin = _create_config_entries_plugin(guest_access_enabled=False)

    with pytest.raises(ActionUnavailable):
        await plugin.handle_config_action("action_enable_guest_access")


def _create_unload_plugin(*, guest_access_enabled: bool) -> PartyPlugin:
    """Create a party plugin wired for a bare unload() call, with no session and no handles."""
    plugin = PartyPlugin.__new__(PartyPlugin)
    plugin.mass = MagicMock()
    plugin.mass.config.get_raw_provider_config_value.return_value = guest_access_enabled
    plugin.logger = MagicMock()
    plugin.config = MagicMock()
    plugin.config.instance_id = "party--test"
    plugin._unregister_handles = []
    plugin._session = None
    plugin._session_lock = asyncio.Lock()
    plugin._revoke_guest_tokens = AsyncMock()  # type: ignore[method-assign]
    return plugin


@pytest.mark.asyncio
async def test_unload_revokes_guest_tokens_when_guest_access_is_off() -> None:
    """Switching guest access off makes the ensuing unload revoke the guest tokens."""
    plugin = _create_unload_plugin(guest_access_enabled=False)

    await plugin.unload()

    cast("AsyncMock", plugin._revoke_guest_tokens).assert_awaited_once()
    # the live stored value is what decides, not the config snapshot taken at init, and an
    # absent key must read as disabled (matching the config entry's default_value)
    cast("MagicMock", plugin.mass.config.get_raw_provider_config_value).assert_called_once_with(
        "party--test", CONF_ENABLE_GUEST_ACCESS, default=False
    )


@pytest.mark.asyncio
async def test_unload_keeps_guest_tokens_on_reload_while_enabled() -> None:
    """A plain reload of the enabled plugin with guest access on leaves the guest tokens intact."""
    plugin = _create_unload_plugin(guest_access_enabled=True)
    plugin.mass.config = await _create_stored_config_controller(guest_access_enabled=True)

    await plugin.unload()

    cast("AsyncMock", plugin._revoke_guest_tokens).assert_not_awaited()


@pytest.mark.asyncio
async def test_unload_revokes_guest_tokens_when_provider_is_disabled() -> None:
    """Disabling the plugin revokes the guest tokens even with guest access still on."""
    plugin = _create_unload_plugin(guest_access_enabled=True)
    plugin.mass.config = await _create_stored_config_controller(
        guest_access_enabled=True, provider_enabled=False
    )

    await plugin.unload()

    cast("AsyncMock", plugin._revoke_guest_tokens).assert_awaited_once()


@pytest.mark.asyncio
async def test_unload_revokes_guest_tokens_on_removal() -> None:
    """Removing the plugin revokes the guest tokens even with guest access still on."""
    plugin = _create_unload_plugin(guest_access_enabled=True)

    await plugin.unload(is_removed=True)

    cast("AsyncMock", plugin._revoke_guest_tokens).assert_awaited_once()


async def _create_stored_config_controller(
    *, guest_access_enabled: bool, provider_enabled: bool = True
) -> ConfigController:
    """Store the party config the way a real save does and return a controller holding it."""
    entries = await _create_config_entries_plugin(
        guest_access_enabled=guest_access_enabled
    ).get_config_entries()
    config = ProviderConfig.parse(
        entries,
        {"type": ProviderType.PLUGIN, "domain": "party", "instance_id": "party--test"},
    )
    config.update({"enabled": provider_enabled, CONF_ENABLE_GUEST_ACCESS: guest_access_enabled})

    controller = ConfigController.__new__(ConfigController)
    controller._data = {"providers": {"party--test": config.to_raw()}}
    controller.initialized = True
    return controller


@pytest.mark.parametrize("guest_access_enabled", [True, False])
@pytest.mark.asyncio
async def test_stored_guest_access_value_survives_a_save(guest_access_enabled: bool) -> None:
    """
    Only non-default values are persisted, so a disabled toggle is stored as an absent key.

    unload() must still read that absent key back as disabled.
    """
    controller = await _create_stored_config_controller(guest_access_enabled=guest_access_enabled)

    stored_values = controller._data["providers"]["party--test"]["values"]
    assert (CONF_ENABLE_GUEST_ACCESS in stored_values) is guest_access_enabled
    assert (
        controller.get_raw_provider_config_value(
            "party--test", CONF_ENABLE_GUEST_ACCESS, default=False
        )
        is guest_access_enabled
    )


@pytest.mark.asyncio
async def test_unload_revokes_guest_tokens_after_a_real_save_of_guest_access_off() -> None:
    """Switching guest access off and reloading revokes the tokens against real stored config."""
    plugin = _create_unload_plugin(guest_access_enabled=True)
    # the real stored config replaces the stub, so the absent key is what drives the outcome
    plugin.mass.config = await _create_stored_config_controller(guest_access_enabled=False)

    await plugin.unload()

    cast("AsyncMock", plugin._revoke_guest_tokens).assert_awaited_once()
