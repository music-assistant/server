"""Tests for deriving a user's music sources from the access records on the sources."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import ProviderSharing, ProviderType, SharedPlayback

from music_assistant.constants import CONF_PROVIDERS
from music_assistant.helpers.provider_access import (
    PlaybackSources,
    access_allows,
    derived_provider_filter,
    hidden_music_sources,
    may_write_to_source,
    own_music_sources,
    playback_instance_for,
    playback_sources,
    playback_sources_for,
    resolve_playback_user_or_stand_in,
    source_access,
    source_owner,
    visible_music_sources,
    visible_playback_sources,
    visible_provider,
)
from tests.common import set_music_source_access

OWNER = "user-owner"
MEMBER = "user-member"
GUEST = "user-guest"


def _user(user_id: str, role: str = UserRole.USER) -> User:
    return User(user_id=user_id, username=user_id, role=role)


def _mass(providers: list[MagicMock] | None = None) -> MagicMock:
    """
    Return a mocked server without any music source configured.

    :param providers: The loaded provider instances; a service without one of them is
        never narrowed for playback.
    """
    mass = MagicMock()
    loaded = providers or []
    mass.get_provider.side_effect = lambda instance_id, **_kwargs: next(
        (prov for prov in loaded if prov.instance_id == instance_id), None
    )
    mass.get_provider_instances.side_effect = lambda domain, return_unavailable=False, **_: [
        prov for prov in loaded if prov.domain == domain and (return_unavailable or prov.available)
    ]
    set_music_source_access(mass, {})
    return mass


def _provider(instance_id: str, is_streaming: bool) -> MagicMock:
    """Return a loaded music provider instance of the service in the given instance id."""
    provider = MagicMock()
    provider.instance_id = instance_id
    provider.domain = instance_id.split("--", maxsplit=1)[0]
    provider.is_streaming_provider = is_streaming
    return provider


@pytest.mark.parametrize(
    ("sharing", "expected"),
    [
        (ProviderSharing.EVERYONE, True),
        (ProviderSharing.MEMBERS, False),
        (ProviderSharing.SELECTED, False),
        (ProviderSharing.PRIVATE, False),
    ],
)
def test_access_allows_anonymous_reaches_everyone_sources_only(
    sharing: ProviderSharing, expected: bool
) -> None:
    """Anonymous playback may only use sources shared with everyone."""
    access = ProviderAccess(owner=OWNER, sharing=sharing, shared_users=[MEMBER])
    assert access_allows(access, None) is expected


def test_access_allows_household_source_for_everyone() -> None:
    """A source without an access record is a household source."""
    assert access_allows(None, None) is True
    assert access_allows(None, _user(GUEST, UserRole.GUEST)) is True


def test_access_allows_owner_of_a_private_source() -> None:
    """The owner may always use its own source, however narrowly it is shared."""
    access = ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE)
    assert access_allows(access, _user(OWNER)) is True
    assert access_allows(access, _user(MEMBER)) is False


def test_access_allows_members_excludes_guests() -> None:
    """MEMBERS covers every role but guest."""
    access = ProviderAccess(owner=OWNER, sharing=ProviderSharing.MEMBERS)
    assert access_allows(access, _user(MEMBER)) is True
    assert access_allows(access, _user("service", UserRole.SERVICE)) is True
    assert access_allows(access, _user("admin", UserRole.ADMIN)) is True
    assert access_allows(access, _user(GUEST, UserRole.GUEST)) is False


def test_access_allows_selected_users_only() -> None:
    """SELECTED covers the listed users only, whatever their role."""
    access = ProviderAccess(
        owner=OWNER, sharing=ProviderSharing.SELECTED, shared_users=[MEMBER, GUEST]
    )
    assert access_allows(access, _user(MEMBER)) is True
    assert access_allows(access, _user(GUEST, UserRole.GUEST)) is True
    assert access_allows(access, _user("someone-else")) is False


def test_visible_music_sources_returns_none_when_everything_is_visible() -> None:
    """A user that may see every music source gets the 'no filter' sentinel."""
    mass = _mass()
    set_music_source_access(
        mass,
        {
            "builtin": None,
            "spotify--aaaa": ProviderAccess(owner=OWNER, sharing=ProviderSharing.MEMBERS),
        },
    )
    assert visible_music_sources(mass, _user(MEMBER)) is None


def test_visible_music_sources_narrows_to_the_allowed_sources() -> None:
    """A hidden source narrows the result to the sources the user may see."""
    mass = _mass()
    set_music_source_access(
        mass,
        {
            "builtin": None,
            "spotify--aaaa": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "tidal--bbbb": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.PRIVATE),
        },
    )
    assert visible_music_sources(mass, _user(MEMBER)) == ["builtin", "tidal--bbbb"]
    assert visible_music_sources(mass, _user(OWNER)) == ["builtin", "spotify--aaaa"]


def test_visible_music_sources_skips_non_music_configs() -> None:
    """Only music sources carry visibility; other provider types are never listed."""
    mass = _mass()
    set_music_source_access(
        mass, {"spotify--aaaa": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE)}
    )
    raw_configs = mass.config.get(CONF_PROVIDERS, {})
    raw_configs["airplay"] = {"type": "player", "domain": "airplay", "instance_id": "airplay"}
    assert visible_music_sources(mass, _user(MEMBER)) == []


def test_visible_music_sources_hides_a_malformed_record() -> None:
    """An access record that can not be read hides its source instead of exposing it."""
    mass = _mass()
    set_music_source_access(mass, {"spotify--aaaa": None, "tidal--bbbb": None})
    mass.config.get(CONF_PROVIDERS, {})["spotify--aaaa"]["access"] = "not-a-record"
    assert visible_music_sources(mass, _user(MEMBER)) == ["tidal--bbbb"]


def test_hidden_music_sources_lists_the_sources_a_user_may_not_see() -> None:
    """The hidden sources are the music sources left out of the user's visible ones."""
    mass = _mass()
    set_music_source_access(
        mass,
        {
            "builtin": None,
            "spotify--aaaa": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--cccc": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.PRIVATE),
            "tidal--bbbb": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.PRIVATE),
        },
    )
    # a service's domain is hidden too once the user may see none of its accounts
    assert hidden_music_sources(mass, _user(MEMBER)) == {"spotify--aaaa"}
    assert hidden_music_sources(mass, _user(OWNER)) == {"spotify--cccc", "tidal--bbbb", "tidal"}


def test_visible_playback_sources_for_anonymous_playback() -> None:
    """Anonymous playback reaches household and everyone-shared sources only."""
    mass = _mass()
    set_music_source_access(
        mass,
        {
            "builtin": None,
            "spotify--aaaa": ProviderAccess(owner=OWNER, sharing=ProviderSharing.EVERYONE),
            "tidal--bbbb": ProviderAccess(owner=OWNER, sharing=ProviderSharing.MEMBERS),
        },
    )
    assert visible_playback_sources(mass, None) == ["builtin", "spotify--aaaa"]


def test_visible_playback_sources_drops_another_account_of_an_own_service() -> None:
    """Owning a source of a service keeps playback off the other accounts of it."""
    mass = _mass([_provider("spotify--mine", is_streaming=True)])
    set_music_source_access(
        mass,
        {
            "builtin": None,
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
            "tidal--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
            "qobuz--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.PRIVATE),
        },
    )

    # browsing still reaches the shared account of the service the user has
    assert visible_music_sources(mass, _user(OWNER)) == [
        "builtin",
        "spotify--mine",
        "spotify--theirs",
        "tidal--theirs",
    ]
    assert visible_playback_sources(mass, _user(OWNER)) == [
        "builtin",
        "spotify--mine",
        "tidal--theirs",
    ]


def test_visible_playback_sources_narrows_a_streaming_service_only() -> None:
    """Accounts of a streaming service share one catalog, local sources are separate libraries."""
    mass = _mass(
        [
            _provider("filesystem_local--mine", is_streaming=False),
            _provider("filesystem_local--household", is_streaming=False),
            _provider("spotify--mine", is_streaming=True),
            _provider("spotify--theirs", is_streaming=True),
        ]
    )
    set_music_source_access(
        mass,
        {
            "filesystem_local--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "filesystem_local--household": None,
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
        },
    )

    assert visible_playback_sources(mass, _user(OWNER)) == [
        "filesystem_local--mine",
        "filesystem_local--household",
        "spotify--mine",
    ]


def test_visible_playback_sources_leaves_a_service_without_an_instance_alone() -> None:
    """With no instance of a service loaded, nothing of it can play, so nothing is narrowed."""
    mass = _mass()
    set_music_source_access(
        mass,
        {
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
        },
    )

    assert visible_playback_sources(mass, _user(OWNER)) is None


def test_visible_playback_sources_ignores_a_disabled_own_service() -> None:
    """A disabled source of a service leaves the shared account of it playable."""
    mass = _mass([_provider("spotify--theirs", is_streaming=True)])
    set_music_source_access(
        mass,
        {
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
        },
    )
    mass.config.get(CONF_PROVIDERS, {})["spotify--mine"]["enabled"] = False

    assert visible_playback_sources(mass, _user(OWNER)) is None


def test_visible_playback_sources_narrows_a_user_that_sees_everything() -> None:
    """A user without any hidden source still gets an explicit set once one is dropped."""
    mass = _mass([_provider("spotify--mine", is_streaming=True)])
    set_music_source_access(
        mass,
        {
            "builtin": None,
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
        },
    )

    assert visible_music_sources(mass, _user(OWNER)) is None
    assert visible_playback_sources(mass, _user(OWNER)) == ["builtin", "spotify--mine"]


def test_visible_playback_sources_leaves_anonymous_playback_alone() -> None:
    """Anonymous playback owns nothing, so every open account of a service stays usable."""
    mass = _mass()
    set_music_source_access(
        mass,
        {
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.EVERYONE),
            "spotify--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
        },
    )

    assert visible_playback_sources(mass, None) is None


def _accounts_mass(access: dict[str, ProviderAccess | None]) -> MagicMock:
    """Return a mocked server with these accounts of one streaming service loaded."""
    mass = _mass([_provider(instance_id, is_streaming=True) for instance_id in access])
    set_music_source_access(mass, access)
    return mass


def test_an_account_shared_by_name_comes_before_one_shared_with_all() -> None:
    """Only the accounts of a service closest to the user play for them."""
    mass = _accounts_mass(
        {
            "spotify--named": ProviderAccess(
                owner=OWNER, sharing=ProviderSharing.SELECTED, shared_users=[MEMBER]
            ),
            "spotify--all": ProviderAccess(owner=OWNER, sharing=ProviderSharing.EVERYONE),
        }
    )

    assert playback_sources_for(mass, _user(MEMBER)) == PlaybackSources(["spotify--named"], [])
    # someone not named still plays from the account shared with all
    assert visible_playback_sources(mass, _user(GUEST, UserRole.GUEST)) == ["spotify--all"]


def test_an_account_set_to_step_in_follows_the_closer_ones() -> None:
    """An account that steps in when the closer ones are busy is kept apart, closest first."""
    mass = _accounts_mass(
        {
            "spotify--all": ProviderAccess(
                owner=MEMBER,
                sharing=ProviderSharing.EVERYONE,
                shared_playback=SharedPlayback.WHEN_BUSY,
            ),
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--named": ProviderAccess(
                owner=MEMBER,
                sharing=ProviderSharing.SELECTED,
                shared_users=[OWNER],
                shared_playback=SharedPlayback.WHEN_BUSY,
            ),
            "spotify--others": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
        }
    )

    assert playback_sources_for(mass, _user(OWNER)) == PlaybackSources(
        ["spotify--mine"], ["spotify--mine"], ("spotify--named", "spotify--all")
    )


def test_an_account_kept_to_its_owner_plays_for_nobody_else() -> None:
    """Others still see such an account, but never play from it."""
    mass = _accounts_mass(
        {
            "spotify--kept": ProviderAccess(
                owner=OWNER, sharing=ProviderSharing.EVERYONE, shared_playback=SharedPlayback.NEVER
            ),
            "spotify--all": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
        }
    )

    assert visible_music_sources(mass, _user(GUEST, UserRole.GUEST)) is None
    assert visible_playback_sources(mass, _user(GUEST, UserRole.GUEST)) == ["spotify--all"]
    assert visible_playback_sources(mass, None) == ["spotify--all"]
    assert visible_playback_sources(mass, _user(OWNER)) == ["spotify--kept"]


def test_a_disabled_account_keeps_nobody_from_one_further_away() -> None:
    """A closer account that can not play leaves the next one in reach."""
    mass = _accounts_mass(
        {
            "spotify--named": ProviderAccess(
                owner=OWNER, sharing=ProviderSharing.SELECTED, shared_users=[MEMBER]
            ),
            "spotify--all": ProviderAccess(owner=OWNER, sharing=ProviderSharing.EVERYONE),
        }
    )
    mass.config.get(CONF_PROVIDERS, {})["spotify--named"]["enabled"] = False

    assert visible_playback_sources(mass, _user(MEMBER)) is None


def test_playback_by_others_is_only_read_for_a_streaming_service() -> None:
    """A local source is a library of its own, so the setting leaves it alone."""
    mass = _mass([_provider("filesystem_local--mine", is_streaming=False)])
    set_music_source_access(
        mass,
        {
            "filesystem_local--mine": ProviderAccess(
                owner=OWNER, sharing=ProviderSharing.EVERYONE, shared_playback=SharedPlayback.NEVER
            )
        },
    )

    assert visible_playback_sources(mass, _user(MEMBER)) is None


def test_playback_instance_for_keeps_a_source_the_user_may_use() -> None:
    """A source within the playback set serves its own items."""
    mass = _mass([_provider("spotify--mine", is_streaming=True)])
    set_music_source_access(
        mass, {"spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE)}
    )

    assert playback_instance_for(mass, "spotify--mine", ["spotify--mine"]) == "spotify--mine"
    assert playback_instance_for(mass, "spotify--theirs", None) == "spotify--theirs"


def test_playback_instance_for_swaps_in_the_own_account_of_a_service() -> None:
    """An account left out of the playback set is served by the user's own account of it."""
    mass = _mass(
        [
            _provider("spotify--mine", is_streaming=True),
            _provider("spotify--theirs", is_streaming=True),
        ]
    )
    set_music_source_access(
        mass,
        {
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
        },
    )

    assert playback_instance_for(mass, "spotify--theirs", ["spotify--mine"]) == "spotify--mine"


def test_playback_instance_for_skips_an_account_that_can_not_play() -> None:
    """An account without a loaded provider plays nothing, so it never stands in."""
    mass = _mass([_provider("spotify--theirs", is_streaming=True)])
    set_music_source_access(
        mass,
        {
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
        },
    )

    assert playback_instance_for(mass, "spotify--theirs", ["spotify--mine"]) is None


def test_playback_instance_for_never_swaps_a_local_source() -> None:
    """Instances of a local source are libraries of their own, so neither stands in."""
    mass = _mass(
        [
            _provider("filesystem_local--mine", is_streaming=False),
            _provider("filesystem_local--theirs", is_streaming=False),
        ]
    )
    set_music_source_access(
        mass,
        {
            "filesystem_local--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "filesystem_local--theirs": ProviderAccess(
                owner=MEMBER, sharing=ProviderSharing.EVERYONE
            ),
        },
    )

    assert (
        playback_instance_for(mass, "filesystem_local--theirs", ["filesystem_local--mine"]) is None
    )


def test_own_music_sources_and_source_owner() -> None:
    """Ownership is read straight off the access record."""
    mass = _mass()
    access = ProviderAccess(owner=OWNER, sharing=ProviderSharing.MEMBERS)
    set_music_source_access(mass, {"builtin": None, "spotify--aaaa": access})
    assert own_music_sources(mass, _user(OWNER)) == ["spotify--aaaa"]
    assert own_music_sources(mass, _user(MEMBER)) == []
    assert own_music_sources(mass, None) == []
    assert source_owner(mass, "spotify--aaaa") == OWNER
    assert source_owner(mass, "builtin") is None
    assert source_access(mass, "spotify--aaaa") == access
    assert source_access(mass, "builtin") is None


@pytest.mark.parametrize(
    ("access", "user", "expected"),
    [
        pytest.param(ProviderAccess(owner=OWNER), _user(OWNER), True, id="owner"),
        pytest.param(
            ProviderAccess(owner=OWNER, sharing=ProviderSharing.EVERYONE),
            _user(MEMBER),
            False,
            id="shared-with-everyone",
        ),
        pytest.param(
            ProviderAccess(owner=OWNER, sharing=ProviderSharing.EVERYONE),
            _user("user-admin", UserRole.ADMIN),
            False,
            id="administrator",
        ),
        pytest.param(None, _user(MEMBER), True, id="without-owner"),
        pytest.param(
            ProviderAccess(sharing=ProviderSharing.MEMBERS),
            _user(GUEST, UserRole.GUEST),
            False,
            id="without-owner-but-hidden",
        ),
    ],
)
def test_may_write_to_source(access: ProviderAccess | None, user: User, expected: bool) -> None:
    """A user may change their own source and a visible one without an owner, nothing else."""
    mass = _mass()
    set_music_source_access(mass, {"spotify--aaaa": access})
    assert may_write_to_source(mass, "spotify--aaaa", user) is expected


def test_visible_provider_checks_the_account_that_serves() -> None:
    """A source is served only to a user who may see the account `get_provider` resolves to."""
    mine = _provider("spotify--mine", is_streaming=True)
    theirs = _provider("spotify--theirs", is_streaming=True)
    plugin = _provider("hass", is_streaming=False)
    mine.type = theirs.type = ProviderType.MUSIC
    plugin.type = ProviderType.PLUGIN
    mass = _mass([mine, theirs, plugin])
    set_music_source_access(
        mass,
        {
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.PRIVATE),
        },
    )

    assert visible_provider(mass, "spotify--mine", _user(OWNER)) is mine
    # a hidden account gives way to the user's own account of the service, if there is one
    assert visible_provider(mass, "spotify--mine", _user(MEMBER)) is theirs
    assert visible_provider(mass, "spotify--mine", _user(GUEST)) is None
    assert visible_provider(mass, "spotify--mine", _user(MEMBER), strict=True) is None
    assert visible_provider(mass, "unknown", _user(OWNER)) is None
    # a plugin is not a music source and no user at all means no narrowing
    assert visible_provider(mass, "hass", _user(MEMBER)) is plugin
    assert visible_provider(mass, "spotify--theirs", None) is theirs

    # an unavailable account resolves to another account of the service: that one is checked
    mine.available = False
    mass.get_provider.side_effect = None
    mass.get_provider.return_value = theirs
    assert visible_provider(mass, "spotify--mine", _user(MEMBER)) is theirs
    assert visible_provider(mass, "spotify--mine", _user(OWNER)) is None
    assert visible_provider(mass, "spotify--mine", _user(GUEST)) is None


def test_derived_provider_filter_is_empty_when_nothing_is_hidden() -> None:
    """The legacy filter shape spells 'sees everything' as an empty list."""
    mass = _mass()
    set_music_source_access(
        mass,
        {
            "spotify--aaaa": None,
            "tidal--bbbb": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
        },
    )
    assert derived_provider_filter(mass, _user(OWNER)) == []
    assert derived_provider_filter(mass, _user(MEMBER)) == ["spotify--aaaa"]


async def test_playback_sources_of_a_queue_item() -> None:
    """The user a queue item plays for decides which sources may serve it."""
    mass = _mass()
    set_music_source_access(
        mass,
        {
            "builtin": None,
            "spotify--aaaa": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "tidal--bbbb": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.PRIVATE),
        },
    )
    queue_item = MagicMock(userid=MEMBER)
    mass.webserver.auth.get_user = AsyncMock(side_effect=_user)

    allowed, preferred, _ = await playback_sources(mass, queue_item)

    assert allowed == ["builtin", "tidal--bbbb"]
    assert preferred == ["tidal--bbbb"]


async def test_playback_sources_of_an_anonymous_queue_item() -> None:
    """A queue item without a user falls back to anonymous playback."""
    mass = _mass()
    set_music_source_access(
        mass,
        {
            "builtin": None,
            "spotify--aaaa": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
        },
    )
    queue_item = MagicMock(userid=None)

    allowed, preferred, _ = await playback_sources(mass, queue_item)

    assert allowed == ["builtin"]
    assert preferred == []


async def test_playback_sources_prefers_the_users_own_account_of_a_service() -> None:
    """The queue plays through the user's own account, never the shared one beside it."""
    mass = _mass([_provider("spotify--mine", is_streaming=True)])
    set_music_source_access(
        mass,
        {
            "builtin": None,
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
        },
    )
    queue_item = MagicMock(userid=OWNER)
    mass.webserver.auth.get_user = AsyncMock(return_value=_user(OWNER))

    allowed, preferred, _ = await playback_sources(mass, queue_item)

    assert allowed == ["builtin", "spotify--mine"]
    assert preferred == ["spotify--mine"]


async def test_playback_sources_skips_a_disabled_own_source() -> None:
    """A disabled source of the user is no playback target to steer to."""
    mass = _mass([_provider("spotify--theirs", is_streaming=True)])
    set_music_source_access(
        mass,
        {
            "spotify--mine": ProviderAccess(owner=OWNER, sharing=ProviderSharing.PRIVATE),
            "spotify--theirs": ProviderAccess(owner=MEMBER, sharing=ProviderSharing.EVERYONE),
        },
    )
    mass.config.get(CONF_PROVIDERS, {})["spotify--mine"]["enabled"] = False
    queue_item = MagicMock(userid=OWNER)
    mass.webserver.auth.get_user = AsyncMock(return_value=_user(OWNER))

    allowed, preferred, _ = await playback_sources(mass, queue_item)

    assert allowed is None
    assert preferred == []


def _sources_of_every_sharing_mode() -> dict[str, ProviderAccess | None]:
    """Return one streaming account per sharing mode, plus a source of the whole home."""
    return {
        "builtin": None,
        **{
            f"{sharing.value}--aaaa": ProviderAccess(
                owner=OWNER, sharing=sharing, shared_users=[MEMBER]
            )
            for sharing in ProviderSharing
        },
    }


async def test_playback_user_of_a_queue_item_with_a_user_is_that_user() -> None:
    """Media for a queue item that plays for a user is fetched as that user."""
    mass = _mass()
    owner = _user(OWNER)
    queue_item = MagicMock(userid=OWNER)
    mass.webserver.auth.get_user = AsyncMock(return_value=owner)

    assert await resolve_playback_user_or_stand_in(mass, queue_item) is owner


async def test_stand_in_for_anonymous_playback_may_use_what_anonymous_playback_may() -> None:
    """The stand-in sees, for every sharing mode, exactly the sources of anonymous playback."""
    sources = _sources_of_every_sharing_mode()
    mass = _mass([_provider(instance_id, is_streaming=True) for instance_id in sources])
    set_music_source_access(mass, sources)
    queue_item = MagicMock(userid=None)

    stand_in = await resolve_playback_user_or_stand_in(mass, queue_item)

    anonymous = visible_playback_sources(mass, None)
    assert anonymous == ["builtin", f"{ProviderSharing.EVERYONE.value}--aaaa"]
    assert visible_music_sources(mass, stand_in) == anonymous
    assert visible_playback_sources(mass, stand_in) == anonymous
    assert hidden_music_sources(mass, stand_in) == hidden_music_sources(mass, None)
    for access in sources.values():
        assert access_allows(access, stand_in) is access_allows(access, None)
    # it owns nothing, so no source is preferred or narrowed for it either
    assert own_music_sources(mass, stand_in) == []
    assert await playback_sources(mass, queue_item) == PlaybackSources(anonymous, [])


async def test_stand_in_for_anonymous_playback_is_unrestricted_where_anonymous_playback_is() -> (
    None
):
    """Without a source that is held back, neither anonymous playback nor its stand-in is."""
    mass = _mass()
    set_music_source_access(
        mass,
        {
            "builtin": None,
            "spotify--aaaa": ProviderAccess(owner=OWNER, sharing=ProviderSharing.EVERYONE),
        },
    )
    queue_item = MagicMock(userid=None)

    stand_in = await resolve_playback_user_or_stand_in(mass, queue_item)

    assert visible_playback_sources(mass, None) is None
    assert visible_music_sources(mass, stand_in) is None
    assert visible_playback_sources(mass, stand_in) is None
