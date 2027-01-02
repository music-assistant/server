"""The install's key with the proxy: creation, registration, tokens and what is stored."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from music_assistant.controllers.config import ConfigController
from music_assistant.controllers.provider_proxy import client
from music_assistant.controllers.provider_proxy.client import (
    ProxyUnavailableError,
    new_key_price_multiplier,
)
from music_assistant.controllers.provider_proxy.constants import (
    IDENTITY_CONFIG_KEY,
    REGISTRATION_TASK_ID,
)
from music_assistant.controllers.provider_proxy.identity import client_id, key_from_text
from music_assistant.helpers.json import json_dumps

from .conftest import (
    DIRECT_BODY,
    NEW_KEY_REGISTERED_AT,
    PROXIED_BODY,
    Answer,
    registration_answer,
    wait_for_registration,
)

if TYPE_CHECKING:
    from .conftest import ManualClock, Rig

REFUSAL = {"error": "invalid_client", "error_description": "Worded for people, free to change"}
NOT_REGISTERED = Answer(401, {}, {**REFUSAL, "reason": "not_registered"})
REVOKED = Answer(401, {}, {**REFUSAL, "reason": "revoked"})
HOUR = 3600
ROLLOUT_END = datetime(2027, 2, 1, tzinfo=UTC).timestamp()


def _stored_identity(rig: Rig) -> dict[str, Any]:
    """Return the identity as stored in the settings."""
    stored = rig.mass.config.get(IDENTITY_CONFIG_KEY)
    assert isinstance(stored, dict)
    return stored


def _stored_client_id(rig: Rig) -> str:
    """Return the client id of the stored key."""
    private_key = rig.mass.config.decrypt_string(_stored_identity(rig)["private_key"])
    return client_id(key_from_text(private_key))


async def test_key_created_on_first_routed_request(rig: Rig) -> None:
    """The first routed request creates and stores the key encrypted, and schedules a registration."""
    assert rig.mass.config.get(IDENTITY_CONFIG_KEY) is None
    assert await rig.get_json("/api/get") == DIRECT_BODY
    stored = _stored_identity(rig)
    assert stored["private_key"].startswith("_encrypted_")
    assert stored["registered_with"] is None
    await wait_for_registration(rig.mass)
    [registration] = rig.proxy.registrations
    assert registration["jwks"]["keys"][0]["x"]
    assert "d" not in registration["jwks"]["keys"][0]
    assert registration["token_endpoint_auth_method"] == "private_key_jwt"
    assert _stored_identity(rig)["registered_with"] == rig.controller._base_url
    assert await rig.get_json("/api/get") == PROXIED_BODY


async def test_registration_is_spread(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first registration waits a random part of ten minutes."""
    delays: list[float] = []
    monkeypatch.setattr(client, "_jitter", lambda spread: spread / 2)
    monkeypatch.setattr(rig.mass, "call_later", lambda delay, *_args, **_kw: delays.append(delay))
    for _ in range(3):
        assert await rig.get_json("/api/get") == DIRECT_BODY
    assert delays == [300]
    assert rig.proxy.registrations == []


async def test_registration_survives_a_restart(rig: Rig) -> None:
    """After a restart the stored registration is used: no second registration."""
    await rig.register()
    first_id = _stored_client_id(rig)
    # the settings are read back from disk
    await rig.mass.config.close()
    # the new config controller registers its API commands again
    rig.mass.command_handlers.clear()
    rig.mass.config = ConfigController(rig.mass)
    await rig.mass.config.setup()
    await rig.restart()
    assert rig.controller._client.registered
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert len(rig.proxy.registrations) == 1
    assert _stored_client_id(rig) == first_id


async def test_failed_registration_is_tried_later(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused registration waits at least the proxy's Retry-After, plus a random part."""
    rig.proxy.register_answers.append(Answer(429, {"Retry-After": "7200"}, {"error": "slow_down"}))
    with pytest.raises(ProxyUnavailableError):
        await rig.controller._client.get_token()
    delays: list[float] = []
    monkeypatch.setattr(client, "_jitter", lambda spread: spread)
    monkeypatch.setattr(rig.mass, "call_later", lambda delay, *_args, **_kw: delays.append(delay))
    await wait_for_registration(rig.mass)
    assert delays == [7200 + 1800]
    assert not rig.controller._client.registered


@pytest.mark.parametrize(("status", "level"), [(429, logging.INFO), (503, logging.WARNING)])
async def test_log_of_a_refused_registration(
    rig: Rig, caplog: pytest.LogCaptureFixture, status: int, level: int
) -> None:
    """Being asked to register later is no warning, a registration that fails is."""
    rig.proxy.register_answers.append(Answer(status, {"Retry-After": "7200"}, {}))
    with pytest.raises(ProxyUnavailableError):
        await rig.controller._client.get_token()
    with caplog.at_level(logging.INFO):
        await wait_for_registration(rig.mass)
    [record] = [record for record in caplog.records if "trying again in" in record.message]
    assert record.levelno == level


async def test_running_registration_is_not_scheduled_again(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token asked for during a registration schedules none; the refusal's wait decides."""
    rig.proxy.register_answers.append(
        Answer(429, {"Retry-After": "7200"}, {"error": "slow_down"}, delay=0.2)
    )
    with pytest.raises(ProxyUnavailableError):
        await rig.controller._client.get_token()
    delays: list[float] = []
    monkeypatch.setattr(client, "_jitter", lambda spread: spread)
    monkeypatch.setattr(rig.mass, "call_later", lambda delay, *_args, **_kw: delays.append(delay))
    async with asyncio.timeout(2):
        while not rig.proxy.registrations:
            await asyncio.sleep(0.01)
    with pytest.raises(ProxyUnavailableError):
        await rig.controller._client.get_token()
    await wait_for_registration(rig.mass)
    assert delays == [7200 + 1800]
    assert len(rig.proxy.registrations) == 1


async def test_unreadable_identity_starts_over(rig: Rig) -> None:
    """An identity that cannot be read counts as none: a new key is made."""
    rig.mass.config.ensure_core_config_base("provider_proxy")
    rig.mass.config.set(IDENTITY_CONFIG_KEY, {"private_key": "_encrypted_garbage"})
    assert not rig.controller._client.registered
    assert await rig.get_json("/api/get") == DIRECT_BODY
    stored = _stored_identity(rig)
    assert stored["private_key"] != "_encrypted_garbage"
    assert _stored_client_id(rig)


async def test_one_token_for_concurrent_requests(rig: Rig) -> None:
    """Concurrent requests share one token request."""
    await rig.register()
    results = await asyncio.gather(*(rig.get_json("/api/get") for _ in range(20)))
    assert results == [PROXIED_BODY] * 20
    assert len(rig.proxy.token_requests) == 1


async def test_token_renewed_before_it_expires(rig: Rig) -> None:
    """A token with less than a minute left is renewed before use."""
    await rig.register()
    rig.proxy.token_lifetime = 60
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert len(rig.proxy.token_requests) == 2


async def test_token_assertion(rig: Rig) -> None:
    """The token request carries a fresh assertion signed by the stored key."""
    await rig.register()
    await rig.get_json("/api/get")
    [form] = rig.proxy.token_requests
    assert form["grant_type"] == "client_credentials"
    assert form["client_assertion_type"] == "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
    assert form["client_assertion"].count(".") == 2


async def test_not_registered_registers_again(rig: Rig) -> None:
    """A proxy that lost the registration gets it again, and the token request is repeated."""
    await rig.register()
    rig.proxy.token_answers.append(NOT_REGISTERED)
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert len(rig.proxy.registrations) == 2
    assert len(rig.proxy.token_requests) == 2


async def test_revoked_stops_for_good(rig: Rig) -> None:
    """A revoked key is remembered: no new key, no more requests to the proxy, after a restart too."""
    await rig.register()
    first_id = _stored_client_id(rig)
    rig.proxy.token_answers.append(REVOKED)
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert rig.counters() == {"fallback_revoked": 2}
    assert _stored_identity(rig)["revoked_by"] == rig.controller._base_url
    assert _stored_client_id(rig) == first_id
    await rig.restart()
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert rig.counters() == {"fallback_revoked": 1}
    assert len(rig.proxy.token_requests) == 1
    assert len(rig.proxy.registrations) == 1
    assert rig.proxy.requests == []
    assert rig.mass.get_task(REGISTRATION_TASK_ID) is None


async def test_slow_down_waits(rig: Rig) -> None:
    """A token refused with slow_down is not asked for again until the wait is over."""
    await rig.register()
    rig.proxy.token_answers.append(Answer(429, {"Retry-After": "600"}, {"error": "slow_down"}))
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert len(rig.proxy.token_requests) == 1
    assert rig.counters() == {"fallback_unauthorized": 2}


async def test_refused_token_waits_the_proxys_retry_after(
    rig: Rig, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any refused token request waits as long as the proxy asks, not only a 429."""
    monkeypatch.setattr(client, "monotonic", clock)
    await rig.register()
    rig.proxy.token_answers.append(
        Answer(400, {"Retry-After": "7200"}, {"error": "invalid_request"})
    )
    assert await rig.get_json("/api/get") == DIRECT_BODY
    clock.now += 3600
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert len(rig.proxy.token_requests) == 1


async def test_refused_token_is_not_used_again(rig: Rig) -> None:
    """A token the proxy refused is dropped, also when no new one can be had."""
    await rig.register()
    assert await rig.get_json("/api/get") == PROXIED_BODY
    rig.proxy.answers.append(Answer(401, {}, {}))
    rig.proxy.token_answers.append(Answer(429, {"Retry-After": "600"}, {"error": "slow_down"}))
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert [seen.headers["Authorization"] for seen in rig.proxy.requests] == [
        "Bearer token-1",
        "Bearer token-1",
    ]
    assert not rig.controller._client.token_valid


async def test_refused_token_keeps_a_newer_one(rig: Rig) -> None:
    """A request refused the old token gets the newer one another request already fetched."""
    await rig.register()
    first = await rig.controller._client.get_token()
    newer = await rig.controller._client.get_token(rejected=first)
    assert newer != first
    assert await rig.controller._client.get_token(rejected=first) == newer
    assert len(rig.proxy.token_requests) == 2


async def test_secrets_stay_out_of_api_and_diagnostics(rig: Rig) -> None:
    """Neither the key nor the token shows in the config API or the diagnostics."""
    await rig.register()
    assert await rig.get_json("/api/get") == PROXIED_BODY
    stored_key = _stored_identity(rig)["private_key"]
    private_key = rig.mass.config.decrypt_string(stored_key)
    token = rig.controller._client._token
    assert token
    config = await rig.mass.config.get_core_config_for_api("provider_proxy")
    diagnostics = await rig.controller.get_diagnostics()
    for output in (json_dumps(config.to_dict()), json_dumps(diagnostics)):
        for secret in (stored_key, private_key, token, rig.controller._base_url):
            assert secret not in output
    assert diagnostics["registered"] is True
    assert diagnostics["token_valid"] is True
    assert diagnostics["routes"] == {
        "test": {
            "refused": False,
            "not_served_s": 0,
            "breaker_open_s": None,
            "counters": {"miss": 1},
        }
    }


@pytest.mark.parametrize(
    ("registered_at", "age", "multiplier"),
    [
        (None, 0, 1),
        (ROLLOUT_END - 1, 0, 1),
        (ROLLOUT_END, 0, 4),
        (ROLLOUT_END, 24 * HOUR - 1, 4),
        (ROLLOUT_END, 24 * HOUR, 2),
        (ROLLOUT_END, 72 * HOUR - 1, 2),
        (ROLLOUT_END, 72 * HOUR, 1),
        # the install's clock runs behind the proxy's
        (ROLLOUT_END, -60, 4),
    ],
)
def test_price_of_a_new_key(registered_at: float | None, age: float, multiplier: int) -> None:
    """A key registered after the rollout pays 4x for a day, 2x until 72 hours, then 1x."""
    now = (registered_at or ROLLOUT_END) + age
    assert new_key_price_multiplier(registered_at, now) == multiplier


@pytest.mark.parametrize("status", [201, 200])
async def test_registration_time_is_stored(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """The proxy's registration time is stored with the key, also on a repeated registration."""
    rig.proxy.register_answers.append(registration_answer(status))
    monkeypatch.setattr(client, "time", lambda: NEW_KEY_REGISTERED_AT + HOUR)
    await rig.register()
    assert _stored_identity(rig)["registered_at"] == NEW_KEY_REGISTERED_AT
    assert rig.controller._client.price_multiplier == 4
    await rig.restart()
    assert rig.controller._client.price_multiplier == 4


@pytest.mark.parametrize("issued_at", [None, "1900000000", 0, -5, True, [1900000000]])
async def test_registration_without_a_usable_time_stores_none(rig: Rig, issued_at: Any) -> None:
    """A registration whose answer names no usable time succeeds, and the key pays 1x."""
    rig.proxy.register_answers.append(registration_answer(issued_at=issued_at))
    await rig.register()
    assert _stored_identity(rig)["registered_at"] is None
    assert rig.controller._client.price_multiplier == 1
    assert await rig.get_json("/api/get") == PROXIED_BODY


async def test_registration_answer_without_a_time_stores_none(rig: Rig) -> None:
    """A registration answered without client_id_issued_at succeeds, and the key pays 1x."""
    rig.proxy.register_answers.append(Answer(201, {}, {"client_id": "thumbprint"}))
    await rig.register()
    assert _stored_identity(rig)["registered_at"] is None
    assert rig.controller._client.price_multiplier == 1


async def test_new_registration_replaces_the_time(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proxy that lost the registration registers the key again, from the time it answers."""
    await rig.register_new_key(monkeypatch, 100 * HOUR)
    assert rig.controller._client.price_multiplier == 1
    rig.proxy.token_answers.append(NOT_REGISTERED)
    rig.proxy.register_answers.append(
        registration_answer(issued_at=NEW_KEY_REGISTERED_AT + 99 * HOUR)
    )
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert _stored_identity(rig)["registered_at"] == NEW_KEY_REGISTERED_AT + 99 * HOUR
    assert rig.controller._client.price_multiplier == 4


async def test_identity_stored_without_a_time_pays_1x(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An identity stored without a registration time stays registered and pays 1x."""
    await rig.register_new_key(monkeypatch, 0)
    stored = _stored_identity(rig)
    del stored["registered_at"]
    rig.mass.config.set(IDENTITY_CONFIG_KEY, stored)
    await rig.restart()
    assert rig.controller._client.registered
    assert rig.controller._client.price_multiplier == 1
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert len(rig.proxy.registrations) == 1


async def test_diagnostics_show_the_price_but_not_the_registration_time(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The diagnostics show the price multiplier of the key, not when it was registered."""
    await rig.register_new_key(monkeypatch, 30 * HOUR)
    diagnostics = await rig.controller.get_diagnostics()
    assert diagnostics["price_multiplier"] == 2
    config = await rig.mass.config.get_core_config_for_api("provider_proxy")
    for output in (json_dumps(config.to_dict()), json_dumps(diagnostics)):
        assert str(NEW_KEY_REGISTERED_AT) not in output
