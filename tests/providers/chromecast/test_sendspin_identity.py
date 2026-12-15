"""
Tests for the identity the Sendspin Cast app reports to the Chromecast Sendspin bridge.

The app connects under its own key and reports that key with its pairing token. The bridge
has the Sendspin provider bind the key to its client before the app is told where to
connect, also for an app it finds running, and the token never reaches a log line.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pychromecast.socket_client import _message_to_string

from music_assistant.providers.chromecast import sendspin_bridge as bridge_module
from music_assistant.providers.chromecast.constants import (
    SENDSPIN_CAST_APP_ID,
    SENDSPIN_CAST_NAMESPACE,
)

from .test_sendspin_app_launch import _make_bridge

if TYPE_CHECKING:
    from music_assistant.providers.chromecast.sendspin_bridge import SendspinChromecastBridge

KEY_ID = "receiver-key"
TOKEN = "secret-pairing-token"


def _with_sendspin(
    bridge: SendspinChromecastBridge, sent_messages: list[dict[str, Any]]
) -> MagicMock:
    """
    Give the bridge a Sendspin provider that records the messages sent when it binds.

    :param bridge: The bridge to give the provider to.
    :param sent_messages: The messages the bridge sent to the Cast app.
    :return: The Sendspin provider.
    """
    sendspin = MagicMock()
    sendspin.server_port = 8927
    sendspin.bind_bridge_receiver = AsyncMock(
        side_effect=lambda *_args: sendspin.sent_before_bind.extend(sent_messages)
    )
    sendspin.sent_before_bind = []
    bridge.mass.get_provider = MagicMock(return_value=sendspin)  # type: ignore[method-assign]
    bridge._sendspin_client = MagicMock()
    return sendspin


async def _settle() -> None:
    """Run the tasks the bridge started to completion, including its sends to the Cast app."""
    current = asyncio.current_task()
    for _ in range(10):
        await asyncio.sleep(0)
        if pending := asyncio.all_tasks() - {current}:
            await asyncio.wait(pending)


async def _start_with_running_app(bridge: SendspinChromecastBridge) -> None:
    """Start the bridge on a device that already runs the Sendspin Cast app."""
    cast_player: Any = bridge.cast_player
    sendspin_server: Any = bridge.sendspin_server
    sendspin_server.register_external_player.return_value.roles_by_family.return_value = []
    cast_player.cc.app_id = SENDSPIN_CAST_APP_ID
    with patch.object(bridge_module, "_build_bridge_hello"):
        await bridge.start()
    await _settle()


async def test_reported_identity_is_bound_before_the_config_is_sent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The app learns where to connect only once its key counts as the bridge client."""
    caplog.set_level(logging.DEBUG)
    bridge, sent_messages = _make_bridge("start")
    sendspin = _with_sendspin(bridge, sent_messages)
    await bridge._launch_sendspin_app()
    controller = bridge_module.SendspinCastController(
        bridge.logger, on_cast_identity=bridge._on_cast_identity
    )

    handled = controller.receive_message(
        MagicMock(), {"type": "identity", "clientId": KEY_ID, "pairingToken": TOKEN}
    )
    await _settle()

    assert handled
    sendspin.bind_bridge_receiver.assert_awaited_once_with("spb_aabbccddeeff", KEY_ID, TOKEN)
    assert [message["type"] for message in sendspin.sent_before_bind] == ["identify"]
    assert [message["type"] for message in sent_messages] == ["identify", "config"]
    assert "playerId" not in sent_messages[1]
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("known_at_start", [True, False])
async def test_running_app_is_asked_for_its_identity(known_at_start: bool) -> None:
    """An app the bridge finds running, at its start or from a later status, is asked too."""
    bridge, sent_messages = _make_bridge("start")
    _with_sendspin(bridge, sent_messages)
    cast_player: Any = bridge.cast_player
    sendspin_server: Any = bridge.sendspin_server
    sendspin_server.register_external_player.return_value.roles_by_family.return_value = []
    if known_at_start:
        cast_player.cc.app_id = SENDSPIN_CAST_APP_ID

    with patch.object(bridge_module, "_build_bridge_hello"):
        await bridge.start()
    if not known_at_start:
        cast_player.cc.app_id = SENDSPIN_CAST_APP_ID
        bridge.on_cast_status_changed(SENDSPIN_CAST_APP_ID)
    await _settle()

    assert [message["type"] for message in sent_messages] == ["identify"]


async def test_launching_app_is_not_asked_twice() -> None:
    """The status of an app the bridge launches itself does not ask it for its identity again."""
    bridge, sent_messages = _make_bridge("start")
    _with_sendspin(bridge, sent_messages)
    cast_player: Any = bridge.cast_player
    launch_app = cast_player.cc.socket_client.receiver_controller.launch_app

    def launch_with_status(app_id: str, **kwargs: Any) -> None:
        launch_app(app_id, **kwargs)
        bridge.on_cast_status_changed(app_id)

    cast_player.cc.socket_client.receiver_controller.launch_app = launch_with_status

    bridge.launch_cast_app()
    assert bridge._launch_task is not None
    await bridge._launch_task
    await _settle()

    assert [message["type"] for message in sent_messages] == ["identify"]


@pytest.mark.parametrize(
    ("stored_key", "adopted"), [(KEY_ID, True), ("key-of-another-launch", False)]
)
async def test_running_app_is_adopted_only_under_its_stored_key(
    stored_key: str, adopted: bool
) -> None:
    """The app this server launched before a restart is adopted, one another sender launched is not."""
    bridge, sent_messages = _make_bridge("start")
    sendspin = _with_sendspin(bridge, sent_messages)
    sendspin.bridge_receiver_key = MagicMock(return_value=stored_key)
    await _start_with_running_app(bridge)

    bridge._on_cast_identity(KEY_ID, TOKEN)
    await _settle()

    assert sendspin.bind_bridge_receiver.await_count == int(adopted)
    expected = ["identify", "config"] if adopted else ["identify"]
    assert [message["type"] for message in sent_messages] == expected


async def test_identity_from_another_app_is_ignored() -> None:
    """Only the Sendspin Cast app has its key bound, not another app that speaks its channel."""
    bridge, sent_messages = _make_bridge("start")
    sendspin = _with_sendspin(bridge, sent_messages)
    cast_player: Any = bridge.cast_player
    cast_player.cc.app_id = "0DDBA11"

    bridge._on_cast_identity(KEY_ID, TOKEN)
    await _settle()

    sendspin.bind_bridge_receiver.assert_not_awaited()


def test_pairing_token_is_blanked_in_pychromecast_logs(caplog: pytest.LogCaptureFixture) -> None:
    """The identity pychromecast logs as it receives it keeps its key and loses its token."""
    caplog.set_level(logging.DEBUG, logger="pychromecast.socket_client")
    logger = logging.getLogger("pychromecast.socket_client")
    log_filter = bridge_module.PairingTokenLogFilter()
    message: Any = SimpleNamespace(
        namespace=SENDSPIN_CAST_NAMESPACE, source_id="receiver-0", destination_id="sender-0"
    )
    identity = {"type": "identity", "clientId": KEY_ID, "pairingToken": TOKEN}
    logger.addFilter(log_filter)
    try:
        logger.debug("Received: %s", _message_to_string(message, identity))
    finally:
        logger.removeFilter(log_filter)

    assert TOKEN not in caplog.text
    assert KEY_ID in caplog.text
