"""Test Nugs.net stream url building for regular, promo/trial and inactive subscriptions."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import AudioError, LoginFailed, MediaNotFoundError

from music_assistant.providers.nugs import CONF_QUALITY, NugsProvider
from tests.common import use_real_create_task

USER_ID = "user-1"
SUBSCRIPTION_BASE = {
    "startedAt": "08/01/2026 00:00:00",
    "endsAt": "09/01/2026 00:00:00",
    "legacySubscriptionId": "legacy-1",
}
LAPSED_SUBSCRIPTION = {
    **SUBSCRIPTION_BASE,
    "plan": {"id": "plan-42"},
    "endsAt": None,
    "isContentAccessible": False,
}


def _stub_account_info(provider: NugsProvider, subscription: dict[str, Any]) -> None:
    """Stub the cached account accessors with the given subscription payload."""
    provider._get_subscription_info = AsyncMock(  # type: ignore[method-assign]
        return_value=subscription
    )
    provider._get_user_id = AsyncMock(return_value=USER_ID)  # type: ignore[method-assign]


def _install_cache_miss(provider: NugsProvider) -> None:
    """Make the @use_cache decorator treat every call as a cache miss."""
    cache: Any = provider.mass.cache
    cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    cache.set = AsyncMock()
    use_real_create_task(provider.mass)


def _stub_http_session(provider: NugsProvider, *bodies: str) -> MagicMock:
    """Stub the http session so subplayer calls return the given bodies in order."""
    bodies = bodies or ('{"streamLink": "https://stream.test/track.m3u8"}',)
    contexts = []
    for body in bodies:
        response = AsyncMock()
        response.raise_for_status = lambda: None
        response.text = AsyncMock(return_value=body)
        get_ctx = AsyncMock()
        get_ctx.__aenter__ = AsyncMock(return_value=response)
        get_ctx.__aexit__ = AsyncMock(return_value=False)
        contexts.append(get_ctx)
    session_get = MagicMock(side_effect=contexts)
    mass: Any = provider.mass
    mass.http_session.get = session_get
    return session_get


def _set_quality(provider: NugsProvider, quality: str) -> None:
    """Configure the stream quality setting on the provider."""
    config: Any = provider.config
    config.get_value.side_effect = lambda key, default=None: {
        "log_level": "GLOBAL",
        CONF_QUALITY: quality,
    }.get(key, default)


@pytest.mark.asyncio
async def test_init_drops_cached_account_info(provider: NugsProvider) -> None:
    """Loading the provider drops the cached account details, which may be another account's."""
    _install_cache_miss(provider)
    subscription = {**SUBSCRIPTION_BASE, "plan": {"id": "plan-42"}}
    provider._get_data = AsyncMock(return_value=subscription)  # type: ignore[method-assign]
    cache: Any = provider.mass.cache
    cache.delete = AsyncMock()
    provider.login = AsyncMock()  # type: ignore[method-assign]

    await provider.handle_async_init()

    assert sorted(c.args[0] for c in cache.delete.await_args_list) == [
        "_get_subscription_info",
        "_get_user_id",
    ]
    assert all(c.kwargs["provider"] == provider.instance_id for c in cache.delete.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "subscription",
    [LAPSED_SUBSCRIPTION, {**SUBSCRIPTION_BASE, "plan": None, "promo": None}],
    ids=["lapsed", "no-plan"],
)
async def test_init_fails_without_streaming_access(
    provider: NugsProvider, subscription: dict[str, Any]
) -> None:
    """The provider does not load for an account without streaming access."""
    _install_cache_miss(provider)
    provider._get_data = AsyncMock(return_value=subscription)  # type: ignore[method-assign]
    cache: Any = provider.mass.cache
    cache.delete = AsyncMock()
    provider.login = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(LoginFailed, match="Check your subscription") as exc:
        await provider.handle_async_init()

    assert exc.value.translation_key == "subscription_required"
    assert exc.value.translation_owner == provider.translation_owner


@pytest.mark.asyncio
async def test_stream_url_fetches_account_info_on_cache_miss(provider: NugsProvider) -> None:
    """Without cached account details the subscription and user id are read from nugs.net."""
    _install_cache_miss(provider)
    subscription = {**SUBSCRIPTION_BASE, "plan": {"id": "plan-42"}}

    async def _fake(nugs_api: str, _endpoint: str, **_kwargs: Any) -> Any:
        return subscription if nugs_api == "subscription" else {"userId": 123}

    provider._get_data = AsyncMock(side_effect=_fake)  # type: ignore[method-assign]
    session_get = _stub_http_session(provider)

    assert await provider._get_stream_url("123") == "https://stream.test/track.m3u8"
    params = session_get.call_args.kwargs["params"]
    assert params["subCostplanIDAccessList"] == "plan-42"
    assert params["nn_userID"] == "123"


@pytest.mark.asyncio
async def test_stream_url_reuses_cached_account_info(provider: NugsProvider) -> None:
    """Cached subscription and user details are reused without asking nugs.net again."""
    cached = {
        "_get_subscription_info": {**SUBSCRIPTION_BASE, "plan": {"id": "plan-42"}},
        "_get_user_id": USER_ID,
    }

    async def _cache_hit(key: str, **_kwargs: Any) -> tuple[Any, bool, bool]:
        return cached[key], True, True

    cache: Any = provider.mass.cache
    cache.get_with_freshness = AsyncMock(side_effect=_cache_hit)
    api_mock = AsyncMock()
    provider._get_data = api_mock  # type: ignore[method-assign]
    session_get = _stub_http_session(provider)

    assert await provider._get_stream_url("123") == "https://stream.test/track.m3u8"
    api_mock.assert_not_awaited()
    params = session_get.call_args.kwargs["params"]
    assert params["nn_userID"] == USER_ID
    assert params["subscriptionID"] == "legacy-1"


@pytest.mark.asyncio
async def test_stream_url_uses_regular_plan(provider: NugsProvider) -> None:
    """A regular subscription passes its own plan id as the cost plan access list."""
    _stub_account_info(provider, {**SUBSCRIPTION_BASE, "plan": {"id": "plan-42"}})
    session_get = _stub_http_session(provider)

    assert await provider._get_stream_url("123") == "https://stream.test/track.m3u8"
    assert session_get.call_args.kwargs["params"]["subCostplanIDAccessList"] == "plan-42"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("missing_date", "start_stamp", "end_stamp"),
    [("endsAt", 1785542400, 0), ("startedAt", 0, 1788220800)],
)
async def test_stream_url_with_null_subscription_date(
    provider: NugsProvider, missing_date: str, start_stamp: int, end_stamp: int
) -> None:
    """The Nugs web player sends zero for a missing subscription date."""
    subscription = {**SUBSCRIPTION_BASE, missing_date: None, "plan": {"id": "p"}}
    _stub_account_info(provider, {**subscription, "isContentAccessible": True})
    session_get = _stub_http_session(provider)

    await provider._get_stream_url("123")

    params = session_get.call_args.kwargs["params"]
    assert params["startDateStamp"] == start_stamp
    assert params["endDateStamp"] == end_stamp


@pytest.mark.asyncio
async def test_stream_url_falls_back_to_promo_plan(provider: NugsProvider) -> None:
    """A trial/promo subscription has plan set to None and its plan id under promo."""
    _stub_account_info(
        provider,
        {**SUBSCRIPTION_BASE, "plan": None, "promo": {"plan": {"id": "promo-7"}}},
    )
    session_get = _stub_http_session(provider)

    assert await provider._get_stream_url("123") == "https://stream.test/track.m3u8"
    assert session_get.call_args.kwargs["params"]["subCostplanIDAccessList"] == "promo-7"


@pytest.mark.asyncio
async def test_lapsed_subscription_at_play_unloads_the_provider(provider: NugsProvider) -> None:
    """A subscription that lapsed while the provider runs fails the track and ends the provider."""
    _stub_account_info(provider, LAPSED_SUBSCRIPTION)
    session_get = _stub_http_session(provider)

    with pytest.raises(AudioError, match="Check your subscription") as exc:
        await provider.get_stream_details("123", MediaType.TRACK)

    assert exc.value.translation_key == "subscription_required"
    assert exc.value.translation_owner == provider.translation_owner
    session_get.assert_not_called()
    assert isinstance(exc.value.__cause__, LoginFailed)
    mass: Any = provider.mass
    mass.call_later.assert_called_once_with(
        1, mass.unload_provider_with_error, provider.instance_id, exc.value.__cause__
    )


@pytest.mark.asyncio
async def test_lapsed_subscription_is_asked_for_once(provider: NugsProvider) -> None:
    """The tracks a queue tries in a row after a lapse cost one subscription request in all."""
    stored: dict[str, Any] = {}

    async def _get(key: str, **_kwargs: Any) -> tuple[Any, bool, bool]:
        return stored.get(key), key in stored, key in stored

    async def _set(key: str, data: Any, **_kwargs: Any) -> None:
        stored[key] = data

    cache: Any = provider.mass.cache
    cache.get_with_freshness = _get
    cache.set = _set
    use_real_create_task(provider.mass)
    api_mock = AsyncMock(return_value=LAPSED_SUBSCRIPTION)
    provider._get_data = api_mock  # type: ignore[method-assign]

    for item_id in range(5):
        with pytest.raises(AudioError, match="Check your subscription"):
            await provider.get_stream_details(str(item_id), MediaType.TRACK)

    api_mock.assert_awaited_once_with("subscription", "")


@pytest.mark.asyncio
async def test_rejected_sign_in_at_play_keeps_the_provider(provider: NugsProvider) -> None:
    """A sign-in that nugs.net rejects while a track starts does not end the provider."""
    _install_cache_miss(provider)
    provider._get_data = AsyncMock(side_effect=LoginFailed("expired"))  # type: ignore[method-assign]

    with pytest.raises(LoginFailed, match="expired"):
        await provider.get_stream_details("123", MediaType.TRACK)

    mass: Any = provider.mass
    mass.call_later.assert_not_called()


@pytest.mark.asyncio
async def test_stream_url_without_any_plan_raises(provider: NugsProvider) -> None:
    """Without a regular or promo plan a clear audio error is raised."""
    _stub_account_info(provider, {**SUBSCRIPTION_BASE, "plan": None, "promo": None})

    with pytest.raises(AudioError):
        await provider._get_stream_url("123")


@pytest.mark.asyncio
@pytest.mark.parametrize(("quality", "platform_id"), [("lossless", 2), ("lossy", -1)])
async def test_stream_url_uses_quality_on_high_quality_plan(
    provider: NugsProvider, quality: str, platform_id: int
) -> None:
    """A plan with high quality streaming requests the configured quality."""
    _set_quality(provider, quality)
    _stub_account_info(provider, {**SUBSCRIPTION_BASE, "plan": {"id": "p", "isHighQuality": True}})
    session_get = _stub_http_session(provider)

    await provider._get_stream_url("123")
    assert session_get.call_args.kwargs["params"]["platformID"] == platform_id


@pytest.mark.asyncio
async def test_stream_url_caps_quality_to_plan(provider: NugsProvider) -> None:
    """A plan without high quality streaming only requests the lossy stream."""
    _set_quality(provider, "lossless")
    _stub_account_info(provider, {**SUBSCRIPTION_BASE, "plan": {"id": "p", "isHighQuality": False}})
    session_get = _stub_http_session(provider)

    await provider._get_stream_url("123")
    assert session_get.call_count == 1
    assert session_get.call_args.kwargs["params"]["platformID"] == -1


@pytest.mark.asyncio
async def test_stream_url_falls_back_to_lossy(provider: NugsProvider) -> None:
    """A track without a stream in the requested quality falls back to lossy."""
    _stub_account_info(provider, {**SUBSCRIPTION_BASE, "plan": {"id": "p", "isHighQuality": True}})
    session_get = _stub_http_session(
        provider, '{"streamLink": ""}', '{"streamLink": "https://stream.test/lossy.m3u8"}'
    )

    assert await provider._get_stream_url("123") == "https://stream.test/lossy.m3u8"
    assert [c.kwargs["params"]["platformID"] for c in session_get.call_args_list] == [2, -1]


@pytest.mark.asyncio
async def test_stream_url_without_any_stream_raises(provider: NugsProvider) -> None:
    """A track without a stream in any quality raises a media not found error."""
    _stub_account_info(provider, {**SUBSCRIPTION_BASE, "plan": {"id": "p", "isHighQuality": True}})
    _stub_http_session(provider, '{"streamLink": ""}', '{"streamLink": ""}')

    with pytest.raises(MediaNotFoundError):
        await provider._get_stream_url("123")
