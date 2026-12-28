"""Tests for the passkeys of users: where they work, adding them and managing them."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fido2.utils import websafe_encode
from fido2.webauthn import AttestedCredentialData
from music_assistant_models.api import CommandMessage
from music_assistant_models.auth import PasskeyInfo, Scope, User, UserRole
from music_assistant_models.errors import (
    AuthenticationRequired,
    InsufficientPermissions,
    InvalidDataError,
    RateLimited,
)

from music_assistant.controllers.webserver import passkeys
from music_assistant.controllers.webserver.controller import CONF_EXTERNAL_URL
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    set_current_user,
    set_custom_role_scopes,
)
from music_assistant.controllers.webserver.helpers.login_flow import AuthTransport
from tests.controllers.webserver.conftest import _create_ws_client
from tests.controllers.webserver.soft_authenticator import (
    CREATE_FLAGS,
    USER_VERIFIED,
    SoftAuthenticator,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.controllers.webserver import WebserverController
    from music_assistant.controllers.webserver.auth import AuthenticationManager

RP_ID = "ma.example.com"
ORIGIN = "https://ma.example.com:8443"
APP_RP_ID = "app.music-assistant.io"
APP_ORIGIN = "https://app.music-assistant.io"
REFUSED = "passkey_registration_failed"


@pytest.fixture
async def auth_manager(webserver: WebserverController) -> AsyncGenerator[AuthenticationManager]:
    """
    Provide an authentication manager on a fresh auth.db, with the passkey commands on the API.

    :param webserver: The webserver of a minimal server.
    """
    auth = webserver.auth
    mass = webserver.mass
    webserver.config = await mass.config.get_core_config("webserver")
    _set_external_url(auth, ORIGIN)
    mass.music = MagicMock()
    mass.music.database.delete = AsyncMock()
    mass.music.playlists.release_user_playlists = AsyncMock()
    mass.music.favorites.release_user = AsyncMock()
    # names the queue in the text of an error
    mass.player_queues = MagicMock()
    await auth.setup()
    commands: tuple[Any, ...] = (
        auth.get_sign_in_options,
        auth.start_passkey_registration,
        auth.finish_passkey_registration,
        auth.get_passkeys,
        auth.rename_passkey,
        auth.delete_passkey,
    )
    for command in commands:
        mass.register_api_command(
            command.api_cmd,
            command,
            authenticated=command.api_authenticated,
            required_scope=command.api_required_scope,
        )
    try:
        yield auth
    finally:
        set_current_user(None)
        await auth.close()


def _set_external_url(auth: AuthenticationManager, url: str | None) -> None:
    """
    Set the External URL of the server.

    :param auth: The authentication manager.
    :param url: The URL, None for no External URL.
    """
    auth.webserver.config.values[CONF_EXTERNAL_URL].value = url


async def _send(
    auth: AuthenticationManager,
    user: User | None,
    command: str,
    transport: AuthTransport = AuthTransport.DIRECT,
    **args: Any,
) -> dict[str, Any]:
    """
    Send a command over a websocket connection and return the answer.

    :param auth: The authentication manager.
    :param user: The user of the connection, None for one that is not signed in.
    :param command: The command.
    :param transport: How the connection reaches the server.
    :param args: The arguments of the command.
    """
    session_id = "session-1" if transport is AuthTransport.REMOTE else None
    client = _create_ws_client(auth.webserver, user=user, webrtc_session_id=session_id)
    client._is_ingress_proxy = transport is AuthTransport.INGRESS
    assert client.auth_transport is transport
    await client._handle_command(CommandMessage("1", command, args))
    reply = await asyncio.wait_for(client._to_write.get(), timeout=10)
    answer: dict[str, Any] = json.loads(reply or "")
    return answer


async def _start(
    auth: AuthenticationManager, user: User, transport: AuthTransport = AuthTransport.DIRECT
) -> tuple[str, dict[str, Any]]:
    """
    Start adding a passkey and return the challenge_id and the options for the browser.

    :param auth: The authentication manager.
    :param user: The user.
    :param transport: How the client reaches the server.
    """
    started = await auth.passkeys.start_registration(user, transport)
    return started["challenge_id"], started["options"]


async def _add_passkey(
    auth: AuthenticationManager,
    user: User,
    name: str | None = None,
    transport: AuthTransport = AuthTransport.DIRECT,
) -> PasskeyInfo:
    """
    Add a passkey of a new authenticator to a user.

    :param auth: The authentication manager.
    :param user: The user.
    :param name: The name of the passkey.
    :param transport: How the client reaches the server.
    """
    challenge_id, options = await _start(auth, user, transport)
    origin = APP_ORIGIN if transport is AuthTransport.REMOTE else ORIGIN
    return await auth.passkeys.finish_registration(
        user, challenge_id, SoftAuthenticator().create(options, origin), name
    )


async def _assert_refused(
    auth: AuthenticationManager, user: User, challenge_id: str, credential: Any
) -> None:
    """
    Check that a passkey is refused with the one error every refusal gets.

    :param auth: The authentication manager.
    :param user: The user who adds the passkey.
    :param challenge_id: The challenge_id to answer.
    :param credential: The answer.
    """
    with pytest.raises(InvalidDataError) as excinfo:
        await auth.passkeys.finish_registration(user, challenge_id, credential)
    assert excinfo.value.translation_key == REFUSED
    assert str(excinfo.value) == "The passkey could not be added"


async def test_a_user_adds_a_passkey(auth_manager: AuthenticationManager) -> None:
    """The passkey a browser makes from the options is stored and returned."""
    auth_manager.webserver.config.values["server_name"].value = "Home"
    user = await auth_manager.create_user(username="anna")
    authenticator = SoftAuthenticator(sign_count=7)

    started = (await _send(auth_manager, user, "auth/passkey/register/options"))["result"]
    options = started["options"]
    answer = await _send(
        auth_manager,
        user,
        "auth/passkey/register/verify",
        challenge_id=started["challenge_id"],
        credential=authenticator.create(options, ORIGIN),
        name="  Phone ",
    )

    assert options["rp"] == {"id": RP_ID, "name": "Music Assistant"}
    assert options["user"] == {
        "id": websafe_encode(user.user_id.encode()),
        "name": "anna @ Home",
        "displayName": "anna @ Home",
    }
    assert options["authenticatorSelection"]["residentKey"] == "required"
    assert options["authenticatorSelection"]["userVerification"] == "required"
    assert options["attestation"] == "none"
    assert options["timeout"] == 300_000
    added = PasskeyInfo.from_dict(answer["result"])
    assert added.credential_id == websafe_encode(authenticator.credential_id)
    assert (added.user_id, added.rp_id, added.name) == (user.user_id, RP_ID, "Phone")
    assert added.usable
    assert added.last_used_at is None
    assert await auth_manager.passkeys.list_passkeys(user.user_id) == [added]
    (row,) = await auth_manager.database.get_rows("webauthn_credentials")
    stored = AttestedCredentialData(row["public_key"])
    numbers = authenticator.key.public_key().public_numbers()
    assert stored.credential_id == authenticator.credential_id
    assert stored.public_key[-2] == numbers.x.to_bytes(32, "big")
    assert row["sign_count"] == 7
    assert sorted(json.loads(row["transports"])) == ["hybrid", "internal"]


@pytest.mark.parametrize(
    ("transport", "external_url", "rp_id", "origin"),
    [
        (AuthTransport.DIRECT, "https://ma.example.com", RP_ID, "https://ma.example.com"),
        (AuthTransport.DIRECT, "https://MA.example.com/music/", RP_ID, "https://ma.example.com"),
        (AuthTransport.DIRECT, "https://ma.example.com:443", RP_ID, "https://ma.example.com"),
        (AuthTransport.DIRECT, "https://ma.example.com:8443", RP_ID, ORIGIN),
        (
            AuthTransport.DIRECT,
            "https://bücher.example:8443",
            "xn--bcher-kva.example",
            "https://xn--bcher-kva.example:8443",
        ),
        (AuthTransport.DIRECT, "http://ma.example.com", None, None),
        (AuthTransport.DIRECT, "https://8.8.8.8", None, None),
        (AuthTransport.DIRECT, "https://[2001:4860:4860::8888]:8443", None, None),
        (AuthTransport.DIRECT, None, None, None),
        (AuthTransport.REMOTE, None, APP_RP_ID, APP_ORIGIN),
        (AuthTransport.REMOTE, ORIGIN, APP_RP_ID, APP_ORIGIN),
        (AuthTransport.INGRESS, ORIGIN, None, None),
    ],
)
async def test_the_connection_decides_where_a_passkey_works(
    auth_manager: AuthenticationManager,
    transport: AuthTransport,
    external_url: str | None,
    rp_id: str | None,
    origin: str | None,
) -> None:
    """
    The login page and a registration get the RP ID of the connection, or none.

    :param transport: How the client reaches the server.
    :param external_url: The External URL.
    :param rp_id: The expected RP ID.
    :param origin: The origin a passkey is accepted from.
    """
    _set_external_url(auth_manager, external_url)
    user = await auth_manager.create_user(username="anna")

    offered = await _send(auth_manager, None, "auth/signin_methods", transport)
    started = await _send(auth_manager, user, "auth/passkey/register/options", transport)

    assert offered["result"]["passkey_rp_id"] == rp_id
    if origin is None:
        assert started["error_code"] == InvalidDataError.error_code
        with pytest.raises(InvalidDataError) as excinfo:
            await auth_manager.passkeys.start_registration(user, transport)
        assert excinfo.value.translation_key == "passkey_requires_public_url"
        return
    assert started["result"]["options"]["rp"]["id"] == rp_id
    added = await auth_manager.passkeys.finish_registration(
        user,
        started["result"]["challenge_id"],
        SoftAuthenticator().create(started["result"]["options"], origin),
    )
    assert added.rp_id == rp_id


@pytest.mark.parametrize(
    ("origin", "changes"),
    [
        ("https://ma.example.com", {}),
        ("http://ma.example.com:8443", {}),
        ("https://other.example.com:8443", {}),
        (APP_ORIGIN, {}),
        (ORIGIN, {"rp_id": APP_RP_ID}),
        (ORIGIN, {"flags": CREATE_FLAGS & ~USER_VERIFIED}),
        (ORIGIN, {"client_data": {"type": "webauthn.get"}}),
        (ORIGIN, {"client_data": {"challenge": websafe_encode(bytes(32))}}),
        (ORIGIN, {"client_data": {"crossOrigin": True, "topOrigin": "https://example.org"}}),
    ],
    ids=[
        "other port",
        "other scheme",
        "other host",
        "remote app",
        "other rp id",
        "user not verified",
        "made for a sign-in",
        "other challenge",
        "in a frame",
    ],
)
async def test_a_passkey_that_does_not_fit_is_refused(
    auth_manager: AuthenticationManager, origin: str, changes: dict[str, Any]
) -> None:
    """
    What the browser signed has to match what the server asked for.

    :param origin: The origin the browser signs.
    :param changes: What else differs from a good answer.
    """
    user = await auth_manager.create_user(username="anna")
    challenge_id, options = await _start(auth_manager, user)
    authenticator = SoftAuthenticator()

    await _assert_refused(
        auth_manager, user, challenge_id, authenticator.create(options, origin, **changes)
    )
    # the refused answer used the challenge up
    await _assert_refused(auth_manager, user, challenge_id, authenticator.create(options, ORIGIN))

    assert await auth_manager.passkeys.list_passkeys(user.user_id) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"rawId": None, "id": None},
        {"rawId": "é", "id": "é"},
        {"id": "AAAA"},
        {"response": None},
        {"response": []},
        {"response": {}},
        {"response": {"clientDataJSON": "AAAA", "attestationObject": "AAAA"}},
        {"clientExtensionResults": 1},
    ],
)
async def test_a_malformed_answer_is_refused(
    auth_manager: AuthenticationManager, changes: dict[str, Any]
) -> None:
    """
    An answer that can not be read gets the same error as one that does not fit.

    :param changes: The members of a good answer that are replaced.
    """
    user = await auth_manager.create_user(username="anna")
    challenge_id, options = await _start(auth_manager, user)
    credential = {**SoftAuthenticator().create(options, ORIGIN), **changes}

    await _assert_refused(auth_manager, user, challenge_id, credential)

    assert await auth_manager.passkeys.list_passkeys(user.user_id) == []


async def test_unknown_transports_are_left_out(auth_manager: AuthenticationManager) -> None:
    """A way to reach the authenticator that the server does not know is not stored."""
    user = await auth_manager.create_user(username="anna")
    challenge_id, options = await _start(auth_manager, user)
    credential = SoftAuthenticator().create(options, ORIGIN)
    credential["response"]["transports"] = ["usb", "telepathy", {}]

    await auth_manager.passkeys.finish_registration(user, challenge_id, credential)

    _, options = await _start(auth_manager, user)
    assert options["excludeCredentials"][0]["transports"] == ["usb"]


async def test_a_challenge_is_used_once(auth_manager: AuthenticationManager) -> None:
    """A second passkey needs a challenge of its own, and an unknown one is refused."""
    user = await auth_manager.create_user(username="anna")
    challenge_id, options = await _start(auth_manager, user)
    await auth_manager.passkeys.finish_registration(
        user, challenge_id, SoftAuthenticator().create(options, ORIGIN)
    )

    for used in (challenge_id, "unknown"):
        await _assert_refused(auth_manager, user, used, SoftAuthenticator().create(options, ORIGIN))

    assert len(await auth_manager.passkeys.list_passkeys(user.user_id)) == 1


async def test_a_challenge_expires(auth_manager: AuthenticationManager) -> None:
    """An answer counts within five minutes only."""
    user = await auth_manager.create_user(username="anna")
    with patch.object(passkeys, "time") as clock:
        clock.monotonic.return_value = 1000.0
        for age, accepted in ((299.0, True), (300.0, False)):
            clock.monotonic.return_value = 1000.0
            challenge_id, options = await _start(auth_manager, user)
            credential = SoftAuthenticator().create(options, ORIGIN)
            clock.monotonic.return_value = 1000.0 + age
            if accepted:
                await auth_manager.passkeys.finish_registration(user, challenge_id, credential)
            else:
                await _assert_refused(auth_manager, user, challenge_id, credential)


async def test_a_challenge_of_another_user_is_refused(auth_manager: AuthenticationManager) -> None:
    """A passkey is added to the user who asked for it only."""
    user = await auth_manager.create_user(username="anna")
    other = await auth_manager.create_user(username="ben")
    challenge_id, options = await _start(auth_manager, user)

    await _assert_refused(
        auth_manager, other, challenge_id, SoftAuthenticator().create(options, ORIGIN)
    )

    assert await auth_manager.database.get_rows("webauthn_credentials") == []


async def test_a_limited_number_of_challenges_is_open(auth_manager: AuthenticationManager) -> None:
    """New ones are refused at the limit, until the open ones expire."""
    user = await auth_manager.create_user(username="anna")
    with patch.object(passkeys, "time") as clock:
        clock.monotonic.return_value = 1000.0
        for _ in range(passkeys.MAX_CHALLENGES):
            await _start(auth_manager, user)
        with pytest.raises(RateLimited):
            await _start(auth_manager, user)

        clock.monotonic.return_value += passkeys.CHALLENGE_TTL
        await _start(auth_manager, user)


async def test_a_known_passkey_is_not_added_again(auth_manager: AuthenticationManager) -> None:
    """The credential id of a passkey is unique, whoever has it."""
    owner = await auth_manager.create_user(username="anna")
    other = await auth_manager.create_user(username="ben")
    authenticator = SoftAuthenticator()
    challenge_id, options = await _start(auth_manager, owner)
    added = await auth_manager.passkeys.finish_registration(
        owner, challenge_id, authenticator.create(options, ORIGIN)
    )

    for user in (owner, other):
        challenge_id, options = await _start(auth_manager, user)
        await _assert_refused(
            auth_manager, user, challenge_id, authenticator.create(options, ORIGIN)
        )

    assert await auth_manager.passkeys.list_passkeys(owner.user_id) == [added]
    assert await auth_manager.passkeys.list_passkeys(other.user_id) == []


async def test_the_browser_is_told_which_passkeys_exist(
    auth_manager: AuthenticationManager,
) -> None:
    """The options name the passkeys of the user on the address of the connection."""
    user = await auth_manager.create_user(username="anna")
    other = await auth_manager.create_user(username="ben")
    own = await _add_passkey(auth_manager, user)
    remote = await _add_passkey(auth_manager, user, transport=AuthTransport.REMOTE)
    await _add_passkey(auth_manager, other)

    for transport, expected in ((AuthTransport.DIRECT, own), (AuthTransport.REMOTE, remote)):
        _, options = await _start(auth_manager, user, transport)
        (excluded,) = options["excludeCredentials"]
        assert excluded["id"] == expected.credential_id
        assert sorted(excluded["transports"]) == ["hybrid", "internal"]


@pytest.mark.parametrize("role", [UserRole.GUEST, UserRole.SERVICE])
async def test_a_shared_account_can_not_have_a_passkey(
    auth_manager: AuthenticationManager, role: UserRole
) -> None:
    """
    A guest and a service account are refused.

    :param role: The role of the account.
    """
    user = await auth_manager.create_user(username="shared", role=role)

    answer = await _send(auth_manager, user, "auth/passkey/register/options")

    assert answer["error_code"] == InsufficientPermissions.error_code


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("register/options", {}),
        ("register/verify", {"challenge_id": "x", "credential": {}}),
        ("list", {}),
        ("rename", {"credential_id": "x", "name": "Phone"}),
        ("delete", {"credential_id": "x"}),
    ],
)
async def test_the_commands_need_a_signed_in_user(
    auth_manager: AuthenticationManager, command: str, args: dict[str, Any]
) -> None:
    """
    A connection that is not signed in can not use them.

    :param command: The command.
    :param args: Its arguments.
    """
    answer = await _send(auth_manager, None, f"auth/passkey/{command}", **args)

    assert answer["error_code"] == AuthenticationRequired.error_code


async def test_the_name_of_a_passkey(auth_manager: AuthenticationManager) -> None:
    """A name is trimmed and has a maximum length, and there is a default at registration."""
    user = await auth_manager.create_user(username="anna")
    set_current_user(user)
    passkey = await _add_passkey(auth_manager, user)
    assert passkey.name == "Passkey"

    await auth_manager.rename_passkey(passkey.credential_id, f" {'x' * 64} ")
    assert [one.name for one in await auth_manager.get_passkeys()] == ["x" * 64]

    challenge_id, options = await _start(auth_manager, user)
    credential = SoftAuthenticator().create(options, ORIGIN)
    for name in ("", "  ", "x" * 65):
        for refused in (
            auth_manager.rename_passkey(passkey.credential_id, name),
            auth_manager.finish_passkey_registration(challenge_id, credential, name),
        ):
            with pytest.raises(InvalidDataError) as excinfo:
                await refused
            assert excinfo.value.translation_key == "passkey_name_invalid"
            assert excinfo.value.translation_args == [64]

    # the browser made the passkey already, so another name can still be given
    added = await auth_manager.finish_passkey_registration(challenge_id, credential, "Tablet")
    assert [one.name for one in await auth_manager.get_passkeys()] == ["x" * 64, "Tablet"]
    assert added.name == "Tablet"


async def test_a_passkey_is_usable_while_the_server_has_its_address(
    auth_manager: AuthenticationManager,
) -> None:
    """The External URL and the Remote Access setting decide, not the connection that asks."""
    user = await auth_manager.create_user(username="anna")
    await _add_passkey(auth_manager, user)
    await _add_passkey(auth_manager, user, transport=AuthTransport.REMOTE)
    remote_access = auth_manager.webserver.remote_access

    for external_url, enabled, expected in (
        (ORIGIN, True, [True, True]),
        (ORIGIN, False, [True, False]),
        ("https://ma.example.com", False, [True, False]),
        ("https://other.example.com", True, [False, True]),
        ("http://ma.example.com", True, [False, True]),
        (None, False, [False, False]),
    ):
        _set_external_url(auth_manager, external_url)
        remote_access._enabled = enabled
        listed = await auth_manager.passkeys.list_passkeys(user.user_id)
        assert [one.rp_id for one in listed] == [RP_ID, APP_RP_ID]
        assert [one.usable for one in listed] == expected
    remote_access._enabled = False


@pytest.mark.parametrize(
    ("external_url", "remote_access_enabled", "addresses"),
    [
        (ORIGIN, True, [ORIGIN, APP_ORIGIN]),
        ("https://ma.example.com:8443/music", False, ["https://ma.example.com:8443"]),
        ("http://ma.example.com", True, [APP_ORIGIN]),
        ("https://192.168.1.10", False, []),
        (None, False, []),
    ],
)
async def test_the_addresses_that_passkeys_work_on(
    auth_manager: AuthenticationManager,
    external_url: str | None,
    remote_access_enabled: bool,
    addresses: list[str],
) -> None:
    """
    The External URL and the Remote Access setting decide where passkeys work.

    :param auth_manager: The authentication manager under test.
    :param external_url: The External URL.
    :param remote_access_enabled: Whether Remote Access is enabled.
    :param addresses: The origins that are listed.
    """
    _set_external_url(auth_manager, external_url)
    remote_access = auth_manager.webserver.remote_access
    remote_access._enabled = remote_access_enabled

    assert await auth_manager.get_passkey_addresses() == addresses
    remote_access._enabled = False


async def test_a_user_manages_its_own_passkeys(auth_manager: AuthenticationManager) -> None:
    """The own passkeys are listed oldest first, renamed and removed."""
    user = await auth_manager.create_user(username="anna")
    first = await _add_passkey(auth_manager, user, "Phone")
    second = await _add_passkey(auth_manager, user, "Tablet")
    # the one stored first is the newest, so only the date can put it last
    await auth_manager.database.update(
        "webauthn_credentials",
        {"credential_id": first.credential_id},
        {"created_at": "2999-01-01T00:00:00+00:00"},
    )

    async def _names() -> list[str]:
        answer = await _send(auth_manager, user, "auth/passkey/list")
        return [one["name"] for one in answer["result"]]

    assert await _names() == ["Tablet", "Phone"]

    answer = await _send(
        auth_manager,
        user,
        "auth/passkey/rename",
        credential_id=first.credential_id,
        name="Old phone",
    )
    assert "error_code" not in answer
    assert await _names() == ["Tablet", "Old phone"]

    answer = await _send(
        auth_manager, user, "auth/passkey/delete", credential_id=second.credential_id
    )
    assert "error_code" not in answer
    assert await _names() == ["Old phone"]


async def test_the_passkeys_of_another_user_need_a_scope(
    auth_manager: AuthenticationManager,
) -> None:
    """Reading users lists them, managing users removes them, and nobody else renames them."""
    user = await auth_manager.create_user(username="anna")
    passkey = await _add_passkey(auth_manager, user)
    target = {"credential_id": passkey.credential_id, "user_id": user.user_id}
    set_custom_role_scopes({"reader": {Scope.USERS_READ}})
    try:
        set_current_user(await auth_manager.create_user(username="ben"))
        with pytest.raises(InsufficientPermissions, match=r"users\.read"):
            await auth_manager.get_passkeys(user.user_id)
        with pytest.raises(InsufficientPermissions, match=r"users\.manage"):
            await auth_manager.delete_passkey(**target)

        set_current_user(await auth_manager.create_user(username="reader", role="reader"))
        assert await auth_manager.get_passkeys(user.user_id) == [passkey]
        with pytest.raises(InsufficientPermissions, match=r"users\.manage"):
            await auth_manager.delete_passkey(**target)
    finally:
        set_custom_role_scopes({})

    set_current_user(await auth_manager.create_user(username="admin", role=UserRole.ADMIN))
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.rename_passkey(passkey.credential_id, "Mine")
    assert excinfo.value.translation_key == "passkey_not_found"
    assert await auth_manager.get_passkeys(user.user_id) == [passkey]

    await auth_manager.delete_passkey(**target)
    assert await auth_manager.get_passkeys(user.user_id) == []


async def test_a_passkey_is_only_found_with_its_user(auth_manager: AuthenticationManager) -> None:
    """A passkey that is not of the given user is refused like one that does not exist."""
    owner = await auth_manager.create_user(username="anna")
    passkey = await _add_passkey(auth_manager, owner)
    # an administrator may remove it, but has to name its user
    set_current_user(await auth_manager.create_user(username="admin", role=UserRole.ADMIN))
    errors = set()

    for credential_id in ("unknown", passkey.credential_id):
        for refused in (
            auth_manager.rename_passkey(credential_id, "Mine"),
            auth_manager.delete_passkey(credential_id),
        ):
            with pytest.raises(InvalidDataError) as excinfo:
                await refused
            errors.add((excinfo.value.translation_key, str(excinfo.value)))

    assert errors == {("passkey_not_found", "The user does not have this passkey")}
    assert await auth_manager.passkeys.list_passkeys(owner.user_id) == [passkey]


async def test_deleting_a_user_removes_its_passkeys(auth_manager: AuthenticationManager) -> None:
    """The passkeys of a deleted user are deleted with it, those of others stay."""
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="anna")
    kept = await _add_passkey(auth_manager, admin)
    await _add_passkey(auth_manager, user)
    set_current_user(admin)

    await auth_manager.delete_user(user.user_id)

    rows = await auth_manager.database.get_rows("webauthn_credentials")
    assert [row["credential_id"] for row in rows] == [kept.credential_id]


async def test_orphaned_passkeys_are_pruned(auth_manager: AuthenticationManager) -> None:
    """A passkey whose user no longer exists is removed by the cleanup."""
    user = await auth_manager.create_user(username="anna")
    gone = await auth_manager.create_user(username="gone")
    kept = await _add_passkey(auth_manager, user)
    await _add_passkey(auth_manager, gone)
    await auth_manager.database.delete("users", {"user_id": gone.user_id})

    await auth_manager._prune_orphaned_user_rows()

    rows = await auth_manager.database.get_rows("webauthn_credentials")
    assert [row["credential_id"] for row in rows] == [kept.credential_id]
