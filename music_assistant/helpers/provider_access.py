"""
Helpers to derive which music sources a user may see, use and change.

Ownership and sharing live on the provider instance (`ProviderConfig.access`); a user's
set of music sources is derived from those records. The derived set is read straight from
the raw provider configs, so disabled and unavailable instances count too. Playback narrows
that set once more: a streaming service is served by the enabled accounts of it that are the
closest to the user only, and by others that are set to step in when those are busy.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import replace
from enum import IntEnum
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from music_assistant_models.access import ProviderAccess
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import ProviderSharing, ProviderType, SharedPlayback
from music_assistant_models.media_items import Album, Artist, MediaItem, Track

from music_assistant.constants import CONF_PROVIDERS, EXTERNAL_ID_PROVIDER, MASS_LOGGER_NAME

if TYPE_CHECKING:
    from music_assistant_models.access import AccessRecord
    from music_assistant_models.media_items import ProviderMapping
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.helpers.provider_access")

# owns no source, is no member of the home and is on no list of selected users
_ANONYMOUS_PLAYBACK_USER: Final = User(
    user_id="anonymous_playback", username="anonymous_playback", role=UserRole.GUEST
)
# a record we can not read hides its source instead of exposing it
_UNREADABLE_ACCESS = ProviderAccess(sharing=ProviderSharing.PRIVATE)


class PlaybackSources(NamedTuple):
    """The music sources that may serve a playback."""

    # the sources that may serve it, or None when every configured music source may
    allowed: list[str] | None
    # the enabled sources the playback user owns, which are to be tried first
    preferred: list[str]
    # accounts of a streaming service that step in, the closest to the user first, once
    # none of the allowed sources can serve it
    stand_ins: tuple[str, ...] = ()

    @property
    def usable(self) -> list[str] | None:
        """Return all sources that may serve the playback, or None for every one there is."""
        return None if self.allowed is None else [*self.allowed, *self.stand_ins]


def access_allows(access: AccessRecord | None, user: User | None) -> bool:
    """
    Return whether the given user may use an object with this access record.

    :param access: The object's access record; None means it is of the whole home.
    :param user: The user to check; None means anonymous playback.
    """
    if access is None:
        return True
    if user is None:
        return access.sharing == ProviderSharing.EVERYONE
    if access.owner == user.user_id:
        return True
    if access.sharing == ProviderSharing.EVERYONE:
        return True
    if access.sharing == ProviderSharing.MEMBERS:
        return user.role != UserRole.GUEST
    if access.sharing == ProviderSharing.SELECTED:
        return user.user_id in access.shared_users
    return False


def visible_music_sources(mass: MusicAssistant, user: User | None) -> list[str] | None:
    """
    Return the instance ids of the music sources the given user may see.

    None means the user may see every configured music source.

    :param mass: The MusicAssistant instance.
    :param user: The user to resolve the music sources for; None for anonymous playback.
    """
    return _visible_sources(_music_sources(mass), user)


def hidden_music_sources(mass: MusicAssistant, user: User | None) -> set[str]:
    """
    Return the instance ids, and service domains, of the music sources the user may not see.

    The domain of a service is included when the user may see none of its accounts, so a
    reference by domain is refused like one by instance id.

    :param mass: The MusicAssistant instance.
    :param user: The user to resolve the music sources for; None for anonymous playback.
    """
    sources = _music_sources(mass)
    hidden = {src.instance_id for src in sources if not access_allows(src.access, user)}
    visible_domains = {src.domain for src in sources if src.instance_id not in hidden}
    return hidden | {src.domain for src in sources if src.domain not in visible_domains}


def visible_playback_sources(mass: MusicAssistant, user: User | None) -> list[str] | None:
    """
    Return the instance ids of the music sources the given playback user may use.

    Of a streaming service only the enabled accounts closest to the user count: their own,
    else the ones shared with them by name, else the ones shared with all. An account that
    plays for its owner only counts for nobody else. Sources whose instances each hold a
    library of their own are never narrowed this way.
    None means every configured music source may be used.

    :param mass: The MusicAssistant instance.
    :param user: The user the playback is for; None for anonymous playback.
    """
    return _playback_reach(mass, user)[0]


def playback_instance_for(
    mass: MusicAssistant, instance_id: str, allowed: list[str] | None
) -> str | None:
    """
    Return the music source that serves an item sitting on the given source, if any.

    An account of a streaming service is served through another allowed account of that
    same service, which resolves the very same item ids. None means no allowed source
    can serve the item.

    :param mass: The MusicAssistant instance.
    :param instance_id: The provider instance the item to play sits on.
    :param allowed: The music sources the playback user may use, or None for all of them.
    """
    if allowed is None or instance_id in allowed:
        return instance_id
    domain = _source_domain(mass, instance_id)
    if not _is_streaming_service(mass, instance_id, domain):
        return None
    # the allowed set is read off the raw configs and keeps disabled instances, so only a
    # loaded and available account of the service can stand in
    return next(
        (
            allowed_id
            for allowed_id in allowed
            if _source_domain(mass, allowed_id) == domain
            and exact_provider(mass, allowed_id) is not None
        ),
        None,
    )


def own_music_sources(mass: MusicAssistant, user: User | None) -> list[str]:
    """
    Return the instance ids of the music sources the given user owns.

    :param mass: The MusicAssistant instance.
    :param user: The user to resolve the music sources for; None for anonymous playback.
    """
    if user is None:
        return []
    return [source.instance_id for source in _music_sources(mass) if _is_owned_by(source, user)]


def source_access(mass: MusicAssistant, instance_id: str) -> ProviderAccess | None:
    """
    Return the access record of the given provider instance, or None for a source of the whole home.

    :param mass: The MusicAssistant instance.
    :param instance_id: The provider instance id to look up.
    """
    raw_conf = mass.config.get(f"{CONF_PROVIDERS}/{instance_id}", {})
    return _parse_access(instance_id, raw_conf)


def source_owner(mass: MusicAssistant, instance_id: str) -> str | None:
    """
    Return the user id owning the given provider instance, or None for a source of the whole home.

    :param mass: The MusicAssistant instance.
    :param instance_id: The provider instance id to look up.
    """
    access = source_access(mass, instance_id)
    return access.owner if access else None


def may_write_to_source(mass: MusicAssistant, instance_id: str, user: User) -> bool:
    """
    Return whether the given user may change what is on the given music source.

    A user may change a source they own, and one without an owner that they may see. A source
    of another user is never theirs to change, whatever it is shared as, also not for an
    administrator.

    :param mass: The MusicAssistant instance.
    :param instance_id: The provider instance id of the music source to change.
    :param user: The user making the change. There is none for an internal caller, which is
        trusted to write everywhere and does not need this check.
    """
    if (owner := source_owner(mass, instance_id)) is not None:
        return owner == user.user_id
    visible = visible_music_sources(mass, user)
    return visible is None or instance_id in visible


def music_sources_access(mass: MusicAssistant) -> dict[str, ProviderAccess | None]:
    """
    Return the access record of every configured music source, by instance id.

    None means a source of the whole home.

    :param mass: The MusicAssistant instance.
    """
    return {source.instance_id: source.access for source in _music_sources(mass)}


def visible_provider(
    mass: MusicAssistant, instance_id_or_domain: str, user: User | None, strict: bool = False
) -> ProviderInstanceType | None:
    """
    Return the loaded provider serving this instance id or domain, if the user may see it.

    An unavailable account of a streaming service resolves to another loaded account of that
    service (see `mass.get_provider`), so the account actually serving is the one checked; one
    hidden from the user gives way to a visible account of the same service, if there is one,
    the user's own account before a shared one.
    Only music sources are narrowed; None for the user means no narrowing at all.

    :param mass: The MusicAssistant instance.
    :param instance_id_or_domain: The provider instance id or domain to look up.
    :param user: The user to check the source for, None for unfiltered access.
    :param strict: Serve exactly this instance, never another account of the service.
    """
    if strict:
        provider = exact_provider(mass, instance_id_or_domain)
    else:
        provider = mass.get_provider(instance_id_or_domain)
        if provider is None and user is not None:
            # an account that is not loaded at all hands the request to another loaded account
            # of its streaming service, as an unavailable one does
            domain = next(
                (s.domain for s in _music_sources(mass) if s.instance_id == instance_id_or_domain),
                None,
            )
            provider = next(
                (
                    other
                    for other in (mass.get_provider_instances(domain) if domain else [])
                    if getattr(other, "is_streaming_provider", False)
                ),
                None,
            )
    if provider is None or user is None or provider.type != ProviderType.MUSIC:
        return provider
    hidden = hidden_music_sources(mass, user)
    if strict or not getattr(provider, "is_streaming_provider", False):
        return None if provider.instance_id in hidden else provider
    if provider.instance_id == instance_id_or_domain and provider.instance_id not in hidden:
        return provider
    # another account of the service serves the request: choose among the visible ones
    candidates = [
        other
        for other in mass.get_provider_instances(provider.domain)
        if other.instance_id not in hidden
    ]
    # the user's own account of the service comes before one merely shared with them
    candidates.sort(key=lambda other: source_owner(mass, other.instance_id) != user.user_id)
    return candidates[0] if candidates else None


def has_visible_source(
    mass: MusicAssistant, provider_mappings: Iterable[ProviderMapping], user: User | None
) -> bool:
    """
    Return whether at least one of the mappings is on a source the user may see.

    Mappings on anything but a music source always count as visible, as does an item
    without mappings.

    :param mass: The MusicAssistant instance.
    :param provider_mappings: The provider mappings of the item.
    :param user: The user to check the sources for, None for unfiltered access.
    """
    if user is None:
        return True
    mappings = list(provider_mappings)
    if not mappings:
        return True
    hidden = hidden_music_sources(mass, user)
    return any(mapping.provider_instance not in hidden for mapping in mappings)


def visible_items[T](mass: MusicAssistant, items: Iterable[T], user: User | None) -> list[T]:
    """
    Return the items, leaving out the media items no source the user may see can serve.

    A media item is kept when at least one of its provider mappings resolves through
    `visible_provider`. An artist, album or track on an account hidden from the user is
    returned as a copy on the account that serves them, so they can play it. An item known only
    by an external id is always kept, as it is looked up on the user's own sources, and so are
    other items, such as folders.

    :param mass: The MusicAssistant instance.
    :param items: The items to narrow.
    :param user: The user to narrow the items for, None for no narrowing at all.
    """
    if user is None or not (hidden := hidden_music_sources(mass, user)):
        return list(items)
    # resolved once per provider instance, as a listing maps onto only a handful of them
    serving: dict[str, str | None] = {}

    def _serving_account(instance_id: str) -> str | None:
        if instance_id not in serving:
            provider = visible_provider(mass, instance_id, user)
            serving[instance_id] = provider.instance_id if provider else None
        return serving[instance_id]

    result: list[T] = []
    for item in items:
        if not isinstance(item, MediaItem) or item.provider == EXTERNAL_ID_PROVIDER:
            result.append(item)
            continue
        if item.provider == "library":
            # a library item is only visible through the exact accounts holding it
            if has_visible_source(mass, item.provider_mappings, user):
                result.append(item)
            continue
        accounts = {
            mapping.provider_instance: account
            for mapping in item.provider_mappings
            if (account := _serving_account(mapping.provider_instance))
        }
        if not accounts:
            continue
        # only these are the same for every account of a service, a playlist can be personal
        if isinstance(item, Artist | Album | Track) and not hidden.isdisjoint(accounts):
            stand_ins = {src: account for src, account in accounts.items() if src in hidden}
            result.append(_on_stand_ins(item, stand_ins))
        else:
            result.append(item)
    return result


def exact_provider(mass: MusicAssistant, instance_id: str) -> ProviderInstanceType | None:
    """
    Return the loaded and available provider with exactly this instance id, if there is one.

    Where `mass.get_provider` widens to another instance of the same domain, this never does,
    so a mapping that passed an access check is not served by an account the user may not use.

    :param mass: The MusicAssistant instance.
    :param instance_id: The provider instance id to look up.
    """
    provider = mass.get_provider(instance_id, return_unavailable=True)
    if provider is None or not provider.available or provider.instance_id != instance_id:
        return None
    return provider


def derived_provider_filter(mass: MusicAssistant, user: User) -> list[str]:
    """
    Return the user's visible music sources as a legacy provider filter list.

    An empty list means the user may see every configured music source.

    :param mass: The MusicAssistant instance.
    :param user: The user to resolve the music sources for.
    """
    visible = visible_music_sources(mass, user)
    return [] if visible is None else visible


def with_derived_provider_filter(mass: MusicAssistant, user: User) -> User:
    """
    Return the user as the API serves it, with its music sources as provider filter.

    :param mass: The MusicAssistant instance.
    :param user: The user to serve.
    """
    return replace(user, provider_filter=derived_provider_filter(mass, user))


async def resolve_playback_user(mass: MusicAssistant, queue_id: str) -> User | None:
    """
    Return the user the queue plays for, None for anonymous playback.

    :param mass: The MusicAssistant instance.
    :param queue_id: The queue the playback belongs to.
    """
    if (pq_data := mass.player_queues.queue_data_or_none(queue_id)) and pq_data.userid:
        return await mass.webserver.auth.get_user(pq_data.userid)
    return None


async def resolve_queue_item_user(mass: MusicAssistant, queue_item: QueueItem) -> User | None:
    """
    Return the user a queue item plays for, None for anonymous playback.

    :param mass: The MusicAssistant instance.
    :param queue_item: The queue item that plays.
    """
    if queue_item.userid:
        return await mass.webserver.auth.get_user(queue_item.userid)
    return None


async def resolve_playback_user_or_stand_in(mass: MusicAssistant, queue_item: QueueItem) -> User:
    """
    Return the user to fetch media as for the playback of a queue item.

    That is the user the item plays for. For anonymous playback it is a stand-in user the
    music source rules give exactly what they give anonymous playback: the sources of the
    whole home and the ones shared with everyone. Media fetched as this user is on a
    source the item's stream may use, where fetching it without a user would use every
    source there is.

    :param mass: The MusicAssistant instance.
    :param queue_item: The queue item that plays.
    """
    return playback_user_or_stand_in(await resolve_queue_item_user(mass, queue_item))


def playback_user_or_stand_in(user: User | None) -> User:
    """
    Return the user to fetch media as for a playback of the given user.

    :param user: The user the playback is for, None for anonymous playback, which gets the
        stand-in user.
    """
    return user or _ANONYMOUS_PLAYBACK_USER


async def playback_sources(mass: MusicAssistant, queue_item: QueueItem) -> PlaybackSources:
    """
    Return the music sources that may serve the user a queue item plays for.

    :param mass: The MusicAssistant instance.
    :param queue_item: The queue item that plays.
    """
    return playback_sources_for(mass, await resolve_queue_item_user(mass, queue_item))


def playback_sources_for(mass: MusicAssistant, user: User | None) -> PlaybackSources:
    """
    Return the music sources that may serve the given playback user.

    The sources :func:`playback_sources` returns once a queue plays for this user.

    :param mass: The MusicAssistant instance.
    :param user: The user the playback is for; None for anonymous playback.
    """
    allowed, stand_ins = _playback_reach(mass, user)
    return PlaybackSources(allowed, _own_enabled_sources(mass, user), stand_ins)


def _on_stand_ins[ItemT: MediaItem](item: ItemT, stand_ins: dict[str, str]) -> ItemT:
    """
    Return a copy of the item, addressed on the accounts that stand in for the ones it is on.

    :param item: The item to copy; it can be shared by all users and is left as it is.
    :param stand_ins: The account that stands in, by the instance id of the account it replaces.
    """
    kept = {m for m in item.provider_mappings if m.provider_instance not in stand_ins}
    moved = {
        # whether the other account holds the item in its library is unknown
        replace(m, provider_instance=stand_ins[m.provider_instance], in_library=None)
        for m in item.provider_mappings - kept
    }
    return replace(
        item,
        provider=stand_ins.get(item.provider, item.provider),
        # built anew for the provider
        uri=None,
        provider_mappings=kept | moved,
    )


class _Closeness(IntEnum):
    """How close an account of a streaming service is to a user, closest first."""

    OWN = 0
    SHARED_BY_NAME = 1
    SHARED_WITH_ALL = 2


class _MusicSource(NamedTuple):
    """A configured music source, as the access rules read it off the raw config."""

    instance_id: str
    domain: str
    enabled: bool
    access: ProviderAccess | None


def _visible_sources(sources: list[_MusicSource], user: User | None) -> list[str] | None:
    """Return the music sources allowed for the user, or None if that is all of them."""
    allowed: list[str] = []
    restricted = False
    for source in sources:
        if access_allows(source.access, user):
            allowed.append(source.instance_id)
        else:
            restricted = True
    return allowed if restricted else None


def _playback_reach(
    mass: MusicAssistant, user: User | None
) -> tuple[list[str] | None, tuple[str, ...]]:
    """
    Return the music sources the playback user may use, and the accounts that step in for them.

    Only a streaming service has one catalog behind its accounts; instances of a local or
    self-hosted source are libraries of their own and never narrow one another.
    """
    sources = _music_sources(mass)
    allowed = _visible_sources(sources, user)
    accounts = [
        source
        for source in sources
        if access_allows(source.access, user)
        and _is_streaming_service(mass, source.instance_id, source.domain)
    ]
    dropped = {source.instance_id for source in accounts if not _plays_for(source, user)}
    closest: dict[str, _Closeness] = {}
    for source in accounts:
        # a disabled account can not play, so it keeps nobody from one further away
        if source.enabled and source.instance_id not in dropped:
            closeness = _closeness(source, user)
            closest[source.domain] = min(closest.get(source.domain, closeness), closeness)
    further = [
        source
        for source in accounts
        if source.instance_id not in dropped
        and _closeness(source, user) > closest.get(source.domain, _Closeness.SHARED_WITH_ALL)
    ]
    dropped.update(source.instance_id for source in further)
    if not dropped:
        return allowed, ()
    stand_ins = sorted(
        (source for source in further if source.enabled and _plays_when_busy(source)),
        key=lambda source: _closeness(source, user),
    )
    # an unrestricted user needs a list of their own once a source is taken out of it
    remaining = allowed if allowed is not None else [source.instance_id for source in sources]
    return (
        [instance_id for instance_id in remaining if instance_id not in dropped],
        tuple(source.instance_id for source in stand_ins),
    )


def _closeness(source: _MusicSource, user: User | None) -> _Closeness:
    """Return how close a music source the user may use is to them."""
    if user is not None and _is_owned_by(source, user):
        return _Closeness.OWN
    if source.access is not None and source.access.sharing == ProviderSharing.SELECTED:
        return _Closeness.SHARED_BY_NAME
    return _Closeness.SHARED_WITH_ALL


def _plays_for(source: _MusicSource, user: User | None) -> bool:
    """Return whether an account the user may use plays for them at all."""
    if source.access is None or source.access.shared_playback != SharedPlayback.NEVER:
        return True
    return user is not None and _is_owned_by(source, user)


def _plays_when_busy(source: _MusicSource) -> bool:
    """Return whether an account steps in for a user whose closer accounts are busy."""
    return source.access is not None and source.access.shared_playback == SharedPlayback.WHEN_BUSY


def _own_enabled_sources(mass: MusicAssistant, user: User | None) -> list[str]:
    """Return the instance ids of the enabled music sources the given user owns."""
    if user is None:
        return []
    return [
        source.instance_id
        for source in _music_sources(mass)
        if source.enabled and _is_owned_by(source, user)
    ]


def _is_owned_by(source: _MusicSource, user: User) -> bool:
    """Return whether the given user owns the given music source."""
    return source.access is not None and source.access.owner == user.user_id


def _source_domain(mass: MusicAssistant, instance_id: str) -> str:
    """Return the provider domain of a music source, read straight off its raw config."""
    raw_conf: dict[str, Any] = mass.config.get(f"{CONF_PROVIDERS}/{instance_id}", {})
    return raw_conf.get("domain") or instance_id


def _is_streaming_service(mass: MusicAssistant, instance_id: str, domain: str) -> bool:
    """
    Return whether the instances of this music service are accounts of one shared catalog.

    Accounts of a streaming service resolve the same item ids, where instances of a local or
    self-hosted source each hold a library of their own. A service without a single loaded
    instance is not one, since none of its instances can play.
    """
    provider = mass.get_provider(instance_id, return_unavailable=True) or next(
        iter(mass.get_provider_instances(domain, return_unavailable=True)), None
    )
    if provider is None:
        # with no instance of the service loaded, none of them can serve playback, so
        # there is nothing to narrow
        return False
    # only the music provider model carries the notion of a shared catalog
    return bool(getattr(provider, "is_streaming_provider", False))


def _music_sources(mass: MusicAssistant) -> list[_MusicSource]:
    """Return every configured music source, read straight off the raw provider configs."""
    return [
        _MusicSource(
            instance_id=instance_id,
            domain=raw_conf.get("domain") or instance_id,
            enabled=raw_conf.get("enabled", True),
            access=_parse_access(instance_id, raw_conf),
        )
        for instance_id, raw_conf in mass.config.get(CONF_PROVIDERS, {}).items()
        if raw_conf.get("type") == ProviderType.MUSIC
    ]


def _parse_access(instance_id: str, raw_conf: dict[str, Any]) -> ProviderAccess | None:
    """Return the access record stored on a raw provider config, if it carries one."""
    if (raw_access := raw_conf.get("access")) is None:
        return None
    try:
        return ProviderAccess.from_dict(raw_access)
    except (ValueError, TypeError) as err:
        LOGGER.debug("Ignoring malformed access record of %s: %s", instance_id, err)
        return _UNREADABLE_ACCESS
