"""Tests for signing in a device that a user approves on another device."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.auth import UserRole
from music_assistant_models.errors import (
    AuthenticationRequired,
    InsufficientPermissions,
    InvalidDataError,
    RateLimited,
)

from music_assistant.controllers.webserver import device_sign_in
from tests.controllers.webserver.test_passkeys import (
    ORIGIN,
    _send,
    _set_external_url,
    auth_manager,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from unittest.mock import MagicMock

    from music_assistant_models.auth import User

    from music_assistant.controllers.webserver.auth import AuthenticationManager

__all__ = ("auth_manager",)

REMOTE_ID = "ABCDEFGHIJKLMNOPQRSTUVWXY9"
TV = "Apple TV (Living room)"
CODE_INVALID = "device_sign_in_code_invalid"
CODE_INVALID_TEXT = "This code is not correct, has expired or was already used"
WRONG_CODE = "AAAAAAA"  # one character short, so never the code of a sign-in
USER_COMMANDS = ("auth/device/get", "auth/device/approve", "auth/device/deny")


@pytest.fixture
def commands(auth_manager: AuthenticationManager) -> AuthenticationManager:
    """
    Provide the authentication manager with the device sign-in commands on the API.

    :param auth_manager: The authentication manager.
    """
    device_commands: tuple[Any, ...] = (
        auth_manager.start_device_sign_in,
        auth_manager.poll_device_sign_in,
        auth_manager.get_device_sign_in,
        auth_manager.approve_device_sign_in,
        auth_manager.deny_device_sign_in,
        auth_manager.login,
    )
    for command in device_commands:
        auth_manager.mass.register_api_command(
            command.api_cmd,
            command,
            authenticated=command.api_authenticated,
            required_scope=command.api_required_scope,
        )
    return auth_manager


@pytest.fixture
def clock() -> Iterator[MagicMock]:
    """Provide the clock of the pending sign-ins, which stands still at 1000 seconds."""
    with patch.object(device_sign_in, "time") as time:
        time.monotonic.return_value = 1000.0
        yield time.monotonic


async def _start(auth: AuthenticationManager, name: str = TV) -> dict[str, Any]:
    """
    Start the sign-in of a device and return the answer.

    :param auth: The authentication manager.
    :param name: The name of the device.
    """
    answer = await _send(auth, None, "auth/device/start", device_name=name)
    result: dict[str, Any] = answer["result"]
    return result


async def _poll(auth: AuthenticationManager, started: dict[str, Any]) -> dict[str, Any]:
    """
    Ask for the outcome of a sign-in and return the answer.

    :param auth: The authentication manager.
    :param started: The answer the sign-in was started with.
    """
    answer = await _send(auth, None, "auth/device/poll", device_code=started["device_code"])
    result: dict[str, Any] = answer["result"]
    return result


async def _count_tokens(auth: AuthenticationManager) -> int:
    """
    Return how many tokens the server gave out.

    :param auth: The authentication manager.
    """
    return len(await auth.database.get_rows("auth_tokens"))


@pytest.mark.parametrize("role", [UserRole.USER, UserRole.ADMIN])
async def test_an_approved_device_is_signed_in_once(
    commands: AuthenticationManager, role: UserRole
) -> None:
    """
    The device gets the answer of auth/login for the user who approved, one time.

    :param role: The role of the user.
    """
    user = await commands.create_user_with_api("anna", "password123", role=role)
    started = await _start(commands)
    code = {"user_code": started["user_code"]}

    assert await _poll(commands, started) == {"success": False, "status": "pending"}
    assert (await _send(commands, user, "auth/device/get", **code))["result"]["device_name"] == TV
    assert await _count_tokens(commands) == 0
    assert (await _send(commands, user, "auth/device/approve", **code))["result"] is None
    assert await _count_tokens(commands) == 0
    approved = await _poll(commands, started)
    again = await _poll(commands, started)

    signed_in = await commands.authenticate_with_token(approved["access_token"])
    assert signed_in is not None
    assert (signed_in.user_id, signed_in.role) == (user.user_id, role)
    (token,) = await commands.database.get_rows("auth_tokens")
    assert (token["name"], token["is_long_lived"]) == (TV, 0)
    login = await _send(commands, None, "auth/login", username="anna", password="password123")
    assert approved == {
        **login["result"],
        "access_token": approved["access_token"],
        "status": "approved",
    }
    assert again == {
        "success": False,
        "status": "expired",
        "error": "This sign-in is invalid or has expired",
        "translation_key": "sign_in_expired",
    }


async def test_polls_at_the_same_time_sign_in_once(commands: AuthenticationManager) -> None:
    """An approved sign-in gives one token, also when the device asks twice at once."""
    user = await commands.create_user(username="anna")
    started = await _start(commands)
    await commands.device_sign_ins.approve(user, started["user_code"])

    answers = await asyncio.gather(*(_poll(commands, started) for _ in range(3)))

    assert sorted(answer["status"] for answer in answers) == ["approved", "expired", "expired"]
    assert await _count_tokens(commands) == 1


async def test_a_denied_device_is_told_once(commands: AuthenticationManager) -> None:
    """A device that a user refused gets the reason and no token."""
    user = await commands.create_user(username="anna")
    started = await _start(commands)

    await _send(commands, user, "auth/device/deny", user_code=started["user_code"])

    assert await _poll(commands, started) == {
        "success": False,
        "status": "denied",
        "error": "This sign-in was denied",
        "translation_key": "device_sign_in_denied",
    }
    assert (await _poll(commands, started))["status"] == "expired"
    assert await _count_tokens(commands) == 0


async def test_start_returns_the_codes(commands: AuthenticationManager) -> None:
    """Every sign-in gets codes of its own, the short one without look-alike characters."""
    first, second = await _start(commands), await _start(commands)

    assert set(first) == {
        "device_code",
        "user_code",
        "verification_url",
        "expires_in",
        "interval",
    }
    assert re.fullmatch(r"[A-HJ-NP-Z2-9]{8}", first["user_code"])
    assert len(first["device_code"]) == 43
    assert (first["expires_in"], first["interval"]) == (600, 2)
    assert first["device_code"] != second["device_code"]
    assert first["user_code"] != second["user_code"]


@pytest.mark.parametrize(
    ("external_url", "remote_access", "address"),
    [
        (ORIGIN, True, f"{ORIGIN}/?"),
        (None, True, f"https://app.music-assistant.io/?remote_id={REMOTE_ID}&"),
        (None, False, "http://192.168.1.2:8095/?"),
    ],
)
async def test_the_link_opens_the_web_app_with_the_code(
    commands: AuthenticationManager, external_url: str | None, remote_access: bool, address: str
) -> None:
    """
    The link is on the address that a phone can reach the server at.

    :param external_url: The External URL.
    :param remote_access: Whether Remote Access is enabled.
    :param address: The address in the link.
    """
    _set_external_url(commands, external_url)
    commands.webserver.config.values["base_url"].value = "http://192.168.1.2:8095"
    commands.webserver.remote_access._remote_id = REMOTE_ID
    commands.webserver.remote_access._enabled = remote_access

    started = await _start(commands)

    assert started["verification_url"] == f"{address}user_code={started['user_code']}"


async def test_the_user_sees_what_to_approve(
    commands: AuthenticationManager, clock: MagicMock
) -> None:
    """The user gets the code, the name of the device and how long the code lasts."""
    user = await commands.create_user(username="anna")
    started = await _start(commands)
    clock.return_value = 1100.5

    answer = await _send(commands, user, "auth/device/get", user_code=started["user_code"])

    assert answer["result"] == {
        "user_code": started["user_code"],
        "device_name": TV,
        "expires_in": 499,
    }


async def test_a_code_may_be_typed_in_any_form(commands: AuthenticationManager) -> None:
    """Lower case, spaces and dashes in a code do not matter."""
    user = await commands.create_user(username="anna")
    code = (await _start(commands))["user_code"]

    for typed in (code.lower(), f"{code[:4]}-{code[4:]}", f" {code[:4]} {code[4:].lower()}\n"):
        request = await commands.device_sign_ins.get_request(user, typed)
        assert request.user_code == code


@pytest.mark.parametrize("name", ["  Apple TV\n (Living   room) ", TV])
async def test_a_device_name_is_kept_on_one_line(
    commands: AuthenticationManager, name: str
) -> None:
    """
    Whitespace around and inside the name is cleaned up.

    :param name: The name the device gives.
    """
    user = await commands.create_user(username="anna")
    started = await _start(commands, name=name)

    request = await commands.device_sign_ins.get_request(user, started["user_code"])

    assert request.device_name == TV


@pytest.mark.parametrize("name", ["", " \n", "x" * 65])
async def test_a_device_needs_a_name(commands: AuthenticationManager, name: str) -> None:
    """
    A name is 1 to 64 characters long.

    :param name: The name the device gives.
    """
    assert commands.device_sign_ins.start("x" * 64)

    with pytest.raises(InvalidDataError) as excinfo:
        commands.device_sign_ins.start(name)

    assert excinfo.value.translation_key == "device_name_invalid"
    assert excinfo.value.translation_args == [64]


@pytest.mark.parametrize("role", [UserRole.GUEST, UserRole.SERVICE])
@pytest.mark.parametrize("command", USER_COMMANDS)
async def test_a_guest_and_a_service_account_can_not_decide(
    commands: AuthenticationManager, role: UserRole, command: str
) -> None:
    """
    Only the account of a person signs in a device.

    :param role: The role of the user.
    :param command: The command.
    """
    user = await commands.create_user(username="anna", role=role)
    started = await _start(commands)

    answer = await _send(commands, user, command, user_code=started["user_code"])

    assert answer["error_code"] == InsufficientPermissions.error_code
    assert (await _poll(commands, started))["status"] == "pending"


@pytest.mark.parametrize("command", USER_COMMANDS)
async def test_deciding_needs_a_sign_in(commands: AuthenticationManager, command: str) -> None:
    """
    A client that is not signed in can not look up or decide on a sign-in.

    :param command: The command.
    """
    started = await _start(commands)

    answer = await _send(commands, None, command, user_code=started["user_code"])

    assert answer["error_code"] == AuthenticationRequired.error_code
    assert (await _poll(commands, started))["status"] == "pending"


@pytest.mark.parametrize("first", ["approve", "deny"])
@pytest.mark.parametrize("command", USER_COMMANDS)
async def test_a_decision_is_final(
    commands: AuthenticationManager, first: str, command: str
) -> None:
    """
    Once a user decided, the code no longer works for any user.

    :param first: The first decision.
    :param command: What another user tries with the code.
    """
    user = await commands.create_user(username="anna")
    other = await commands.create_user(username="ben")
    started = await _start(commands)
    code = {"user_code": started["user_code"]}
    await _send(commands, user, f"auth/device/{first}", **code)

    answer = await _send(commands, other, command, **code)

    assert answer["error_code"] == InvalidDataError.error_code
    assert answer["details"] == CODE_INVALID_TEXT
    outcome = await _poll(commands, started)
    if first == "approve":
        assert outcome["user"]["user_id"] == user.user_id
    else:
        assert outcome["status"] == "denied"


@pytest.mark.parametrize("command", USER_COMMANDS)
async def test_an_unknown_user_code_is_refused(
    commands: AuthenticationManager, command: str
) -> None:
    """
    A code that no sign-in has gets the same error as one that was used.

    :param command: The command.
    """
    user = await commands.create_user(username="anna")

    answer = await _send(commands, user, command, user_code=WRONG_CODE)

    assert answer["error_code"] == InvalidDataError.error_code
    assert answer["details"] == CODE_INVALID_TEXT


async def test_an_unknown_device_code_reads_as_expired(commands: AuthenticationManager) -> None:
    """A device can not tell a sign-in that ended from one that never was."""
    answer = await _poll(commands, {"device_code": "unknown"})

    assert (answer["success"], answer["status"]) == (False, "expired")
    assert answer["translation_key"] == "sign_in_expired"


@pytest.mark.parametrize("is_approved", [False, True])
async def test_a_sign_in_expires(
    commands: AuthenticationManager, clock: MagicMock, is_approved: bool
) -> None:
    """
    After ten minutes neither code works, also when the user approved it before.

    :param is_approved: Whether the user approved it in time.
    """
    user = await commands.create_user(username="anna")
    started = await _start(commands)
    clock.return_value = 1599.9
    assert (await _poll(commands, started))["status"] == "pending"
    if is_approved:
        await commands.device_sign_ins.approve(user, started["user_code"])

    clock.return_value = 1600.0

    with pytest.raises(InvalidDataError) as excinfo:
        await commands.device_sign_ins.approve(user, started["user_code"])
    assert excinfo.value.translation_key == CODE_INVALID
    assert (await _poll(commands, started))["status"] == "expired"
    assert await _count_tokens(commands) == 0


async def test_the_number_of_open_sign_ins_is_limited(
    commands: AuthenticationManager, clock: MagicMock
) -> None:
    """At most 100 sign-ins are open at once, and those that ended make room."""
    user = await commands.create_user(username="anna")
    started = [await _start(commands) for _ in range(100)]

    answer = await _send(commands, None, "auth/device/start", device_name=TV)
    assert answer["error_code"] == RateLimited.error_code
    assert (await _poll(commands, started[0]))["status"] == "pending"

    await commands.device_sign_ins.deny(user, started[0]["user_code"])
    await _poll(commands, started[0])
    assert await _start(commands)
    answer = await _send(commands, None, "auth/device/start", device_name=TV)
    assert answer["error_code"] == RateLimited.error_code

    clock.return_value = 1600.0
    assert await _start(commands)


@pytest.mark.parametrize("change", ["disabled", "deleted"])
async def test_the_user_must_still_exist_and_be_enabled(
    commands: AuthenticationManager, change: str
) -> None:
    """
    A user who may not sign in any more does not sign in a device it approved before.

    :param change: What happened to the user after it approved.
    """
    user = await commands.create_user(username="anna")
    started = await _start(commands)
    await commands.device_sign_ins.approve(user, started["user_code"])
    if change == "disabled":
        await commands.database.update("users", {"user_id": user.user_id}, {"enabled": 0})
    else:
        await commands.database.delete("users", {"user_id": user.user_id})

    outcome = await _poll(commands, started)

    assert (outcome["success"], outcome["status"]) == (False, "denied")
    assert outcome["error"]
    if change == "disabled":
        assert outcome["translation_key"] == "user_account_disabled"
    assert await _count_tokens(commands) == 0


async def test_a_disabled_password_sign_in_does_not_matter(
    commands: AuthenticationManager,
) -> None:
    """The sign-in policy limits passwords only."""
    user = await commands.create_user_with_api("anna", "password123")
    with patch.object(commands.policy, "is_password_login_enabled", AsyncMock(return_value=False)):
        login = await _send(commands, None, "auth/login", username="anna", password="password123")
        started = await _start(commands)
        await commands.device_sign_ins.approve(user, started["user_code"])
        outcome = await _poll(commands, started)

    assert login["result"]["translation_key"] == "password_login_disabled"
    assert outcome["status"] == "approved"


async def _give_wrong_codes(auth: AuthenticationManager, user: User) -> list[int]:
    """
    Give five wrong user codes at once and return the error codes.

    :param auth: The authentication manager.
    :param user: The user, who gives each code on a connection of its own.
    """
    answers = await asyncio.gather(
        *(_send(auth, user, "auth/device/get", user_code=WRONG_CODE) for _ in range(5))
    )
    return sorted(answer["error_code"] for answer in answers)


async def test_wrong_user_codes_are_throttled_per_user(commands: AuthenticationManager) -> None:
    """After three wrong codes a user has to wait, on any connection, and others do not."""
    user = await commands.create_user(username="anna")
    other = await commands.create_user(username="ben")
    started = await _start(commands)
    code = {"user_code": started["user_code"]}

    refused = await _give_wrong_codes(commands, user)

    assert refused == sorted([InvalidDataError.error_code] * 3 + [RateLimited.error_code] * 2)
    for command in USER_COMMANDS:
        answer = await _send(commands, user, command, **code)
        assert answer["error_code"] == RateLimited.error_code
    assert (await _poll(commands, started))["status"] == "pending"
    assert "result" in await _send(commands, other, "auth/device/approve", **code)


async def test_a_right_user_code_does_not_clear_the_wrong_ones(
    commands: AuthenticationManager,
) -> None:
    """A user can not get around the limit with the code of a sign-in of its own."""
    user = await commands.create_user(username="anna")
    started = await _start(commands)

    for user_code in (WRONG_CODE, WRONG_CODE, started["user_code"], WRONG_CODE):
        await _send(commands, user, "auth/device/get", user_code=user_code)

    answer = await _send(commands, user, "auth/device/get", user_code=started["user_code"])
    assert answer["error_code"] == RateLimited.error_code
