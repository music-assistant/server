"""Test Nugs.net stream url building for regular, promo/trial and inactive subscriptions."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.errors import AudioError, MediaNotFoundError

from music_assistant.models.music_provider import ProviderSubscriptionError
from music_assistant.providers.nugs import CONF_QUALITY, NugsProvider
from tests.common import use_real_create_task

USER_ID = "user-1"
SUBSCRIPTION_BASE = {
    "startedAt": "08/01/2026 00:00:00",
    "endsAt": "09/01/2026 00:00:00",
    "legacySubscriptionId": "legacy-1",
}


def _stub_account_info(provider: NugsProvider, subscription: dict[str, Any]) -> None:
    """Exercise the cached subscription lookup with a stubbed API response."""
    _install_cache_miss(provider)
    provider._get_data = AsyncMock(return_value=subscription)  # type: ignore[method-assign]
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
async def test_stream_url_lapsed_plan(provider: NugsProvider) -> None:
    """A retained plan without streaming access must not trigger a stream request."""
    _stub_account_info(
        provider,
        {**SUBSCRIPTION_BASE, "plan": {"id": "p"}, "endsAt": None, "isContentAccessible": False},
    )
    session_get = _stub_http_session(provider)

    with pytest.raises(ProviderSubscriptionError, match="Check your subscription") as exc:
        await provider._get_stream_url("123")

    assert exc.value.translation_key == "subscription_required"
    assert exc.value.translation_owner == provider.translation_owner
    session_get.assert_not_called()
    cache: Any = provider.mass.cache
    cache.set.assert_not_called()

    renewed = {**SUBSCRIPTION_BASE, "plan": {"id": "p"}, "isContentAccessible": True}
    provider._get_data = AsyncMock(return_value=renewed)  # type: ignore[method-assign]
    assert await provider._get_stream_url("123") == "https://stream.test/track.m3u8"
    cache.set.assert_awaited_once()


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
