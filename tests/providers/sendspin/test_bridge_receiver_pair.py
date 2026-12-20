"""
Tests for binding and pairing the receiver app a bridge launches, such as the Sendspin Cast app.

The app connects under its own key, which is bound to the client id of the bridge. Its
pairing record is stored under that key, and a new launch reports a new key, so the record
of the key it reported before has to go.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from aiosendspin.models.types import PairMethod
from aiosendspin.noise.keys import PSK_SIZE, b64url_encode
from aiosendspin.noise.pairing_token import PSKPairingToken, encode_psk_token
from aiosendspin.noise.trust_store import InMemoryServerPairingStore, PskCategory

from music_assistant.providers.sendspin.bridge_receiver_pair import BridgeReceiverAutoPairer
from music_assistant.providers.sendspin.constants import CONF_BRIDGE_RECEIVER_KEY
from music_assistant.providers.sendspin.provider import SendspinProvider

from .test_pairing_eviction import _record
from .test_pin_session import _FakeServerApi, _make_provider, _offer

if TYPE_CHECKING:
    from aiosendspin.server import SendspinServer

    from music_assistant.mass import MusicAssistant

BRIDGE_ID = "spb_aabbccddeeff"
KEY_ID = b64url_encode(bytes(range(32)))
OLD_KEY_ID = b64url_encode(bytes(range(32, 64)))
PAIRING_PSK = bytes(range(100, 100 + PSK_SIZE))
TOKEN = encode_psk_token(PSKPairingToken(client_id=KEY_ID, pairing_psk=PAIRING_PSK))


class _BoundServerApi(_FakeServerApi):
    """Server stand-in whose bridge client is bound to the key of its receiver app."""

    def external_player_key(self, client_id: str) -> str | None:
        return KEY_ID if client_id == BRIDGE_ID else None


def _make_pairer(
    monkeypatch: pytest.MonkeyPatch, psk_category: PskCategory
) -> tuple[BridgeReceiverAutoPairer, _BoundServerApi]:
    api = _BoundServerApi(_offer(PairMethod.PAIRING_PSK), await_pin=False)
    cast("Any", api).pairing_store = InMemoryServerPairingStore()
    cast("Any", api._client).connection_security = Mock(psk_category=psk_category)
    provider, _ = _make_provider(api, monkeypatch)
    return BridgeReceiverAutoPairer(provider), api


async def _settle(pairer: BridgeReceiverAutoPairer) -> None:
    while pairer._tasks:
        await asyncio.gather(*pairer._tasks.values())
        await asyncio.sleep(0)


async def test_bound_client_is_paired_with_the_token_of_its_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The token names the app's key, and pairs the bridge client that key is bound to."""
    pairer, api = _make_pairer(monkeypatch, PskCategory.SENTINEL)

    pairer.keep_token(BRIDGE_ID, TOKEN)
    await _settle(pairer)

    assert [(a.client_id, a.pairing_psk) for a in api.attempts] == [(KEY_ID, PAIRING_PSK)]


async def test_paired_app_that_reconnects_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A paired app is found by the record of its key, so its reconnect is not paired again."""
    pairer, api = _make_pairer(monkeypatch, PskCategory.LONG_TERM)
    await cast("Any", api).pairing_store.store_record(_record(KEY_ID))
    pairer.keep_token(BRIDGE_ID, TOKEN)
    await _settle(pairer)

    pairer.on_client_connected(BRIDGE_ID)
    await _settle(pairer)

    assert api.attempts == []


class _BindingServerApi:
    """Server stand-in with the binding surface and a real pairing store."""

    def __init__(self) -> None:
        self.pairing_store = InMemoryServerPairingStore()
        self.bound: dict[str, str] = {}
        self.clients: set[str] = set()

    def bind_external_player_key(self, client_id: str, key_id: str | None) -> None:
        if key_id is not None:
            self.bound[client_id] = key_id

    def external_player_key(self, client_id: str) -> str | None:
        return self.bound.get(client_id)

    def get_client(self, client_id: str) -> object | None:
        return object() if client_id in self.clients else None

    async def remove_client(self, client_id: str) -> None:
        self.clients.discard(client_id)

    async def revoke_unpaired(self, client_id: str) -> None:
        pass


def _make_binding_provider(
    api: _BindingServerApi, stored: dict[tuple[str, str], Any]
) -> tuple[SendspinProvider, MagicMock]:
    """Build a provider that stores the values of its protocols in the given dict, and has read them."""
    provider = SendspinProvider.__new__(SendspinProvider)
    mass = MagicMock()
    mass.loop = asyncio.get_running_loop()
    mass.config.get_protocol_ids_of_provider = lambda _instance_id: [pid for pid, _key in stored]
    mass.config.get_protocol_value = lambda protocol_id, key: stored.get((protocol_id, key))
    mass.config.set_protocol_value = lambda protocol_id, key, value: stored.__setitem__(
        (protocol_id, key), value
    )
    mass.players.remove_protocol = AsyncMock()
    provider.mass = cast("MusicAssistant", mass)
    provider.server_api = cast("SendspinServer", api)
    provider.logger = logging.getLogger("test.sendspin.bridge_receiver")
    provider.config = MagicMock(instance_id="sendspin")
    provider._bridge_receiver_keys = provider._read_bridge_receiver_keys()
    pairer = Mock()
    provider._bridge_receiver_pairer = pairer
    return provider, pairer


async def test_new_key_drops_the_record_of_the_stored_key() -> None:
    """A relaunched app reports a new key, and the record of the key stored before goes."""
    api = _BindingServerApi()
    await api.pairing_store.store_record(_record(OLD_KEY_ID))
    # stored by a run before a restart, so the provider has nothing of it in memory
    stored: dict[tuple[str, str], Any] = {(BRIDGE_ID, CONF_BRIDGE_RECEIVER_KEY): OLD_KEY_ID}
    provider, pairer = _make_binding_provider(api, stored)

    await provider.bind_bridge_receiver(BRIDGE_ID, KEY_ID, TOKEN)

    assert api.bound == {BRIDGE_ID: KEY_ID}
    pairer.keep_token.assert_called_once_with(BRIDGE_ID, TOKEN)
    assert await api.pairing_store.record_by_client_id(OLD_KEY_ID) is None
    assert stored[(BRIDGE_ID, CONF_BRIDGE_RECEIVER_KEY)] == KEY_ID


async def test_same_key_keeps_its_record() -> None:
    """An app still running from before a restart reports its key again, and stays paired."""
    api = _BindingServerApi()
    await api.pairing_store.store_record(_record(KEY_ID))
    stored: dict[tuple[str, str], Any] = {(BRIDGE_ID, CONF_BRIDGE_RECEIVER_KEY): KEY_ID}
    provider, _ = _make_binding_provider(api, stored)

    await provider.bind_bridge_receiver(BRIDGE_ID, KEY_ID, TOKEN)

    assert await api.pairing_store.record_by_client_id(KEY_ID) is not None


async def test_app_connected_under_its_own_key_is_no_player_of_its_own() -> None:
    """An app that connected before its bridge bound its key leaves no separate player behind."""
    api = _BindingServerApi()
    api.clients.add(KEY_ID)
    provider, _ = _make_binding_provider(api, {})

    await provider.bind_bridge_receiver(BRIDGE_ID, KEY_ID, TOKEN)

    assert api.get_client(KEY_ID) is None
    cast("AsyncMock", provider.mass.players.remove_protocol).assert_awaited_once_with(KEY_ID)


@pytest.mark.parametrize("removed_by", ["bridge", "player_removal"])
async def test_removed_output_drops_the_record_of_its_app(removed_by: str) -> None:
    """The record of the app of a bridge removed for good goes, also with no launch since a restart."""
    api = _BindingServerApi()
    await api.pairing_store.store_record(_record(KEY_ID))
    stored: dict[tuple[str, str], Any] = {(BRIDGE_ID, CONF_BRIDGE_RECEIVER_KEY): KEY_ID}
    provider, pairer = _make_binding_provider(api, stored)
    # removing the player deletes its config before its bridge is removed
    stored.clear()

    if removed_by == "bridge":
        await provider.forget_bridge_receiver(BRIDGE_ID)
    else:
        # a player whose Cast device is offline has no bridge to remove
        cast("Any", provider)._refresh_player = AsyncMock()
        await provider.on_protocol_removed(BRIDGE_ID)

    assert await api.pairing_store.record_by_client_id(KEY_ID) is None
    pairer.forget_token.assert_called_once_with(BRIDGE_ID)


async def test_identity_reported_during_a_bind_keeps_the_newer_key() -> None:
    """A bind still removing the standalone client of an older key does not undo a newer bind."""
    api = _BindingServerApi()
    api.clients.add(OLD_KEY_ID)
    stored: dict[tuple[str, str], Any] = {}
    provider, _ = _make_binding_provider(api, stored)
    release = asyncio.Event()

    async def remove_client_when_released(client_id: str) -> None:
        await release.wait()
        api.clients.discard(client_id)

    cast("Any", api).remove_client = remove_client_when_released
    older_bind = asyncio.create_task(provider.bind_bridge_receiver(BRIDGE_ID, OLD_KEY_ID, TOKEN))
    await asyncio.sleep(0)
    await provider.bind_bridge_receiver(BRIDGE_ID, KEY_ID, TOKEN)
    await api.pairing_store.store_record(_record(KEY_ID))
    release.set()
    await older_bind

    assert api.bound == {BRIDGE_ID: KEY_ID}
    assert stored[(BRIDGE_ID, CONF_BRIDGE_RECEIVER_KEY)] == KEY_ID
    assert await api.pairing_store.record_by_client_id(KEY_ID) is not None
