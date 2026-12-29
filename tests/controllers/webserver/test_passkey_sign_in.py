"""Tests for signing in with a passkey, and for a passkey as one of the ways to sign in."""

from __future__ import annotations

import asyncio
import hashlib
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from fido2.utils import websafe_decode, websafe_encode
from music_assistant_models.auth import AuthProviderType, SignInMethod, User, UserRole
from music_assistant_models.enums import EventType
from music_assistant_models.errors import AuthenticationFailed, InvalidDataError, RateLimited

from music_assistant.controllers.webserver import passkeys
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    set_current_client_id,
    set_current_user,
)
from music_assistant.controllers.webserver.helpers.auth_providers import AuthFailure
from music_assistant.controllers.webserver.helpers.login_flow import AuthTransport, ExternalIdentity
from music_assistant.helpers.datetime import utc
from music_assistant.models.auth_provider import AuthProvider
from tests.controllers.webserver.soft_authenticator import (
    GET_FLAGS,
    USER_VERIFIED,
    SoftAuthenticator,
)
from tests.controllers.webserver.test_passkeys import (
    APP_ORIGIN,
    APP_RP_ID,
    ORIGIN,
    RP_ID,
    _send,
    _set_external_url,
    auth_manager,
)

if TYPE_CHECKING:
    from music_assistant.controllers.webserver.auth import AuthenticationManager

__all__ = ("auth_manager",)

REMOTE_ID = "ABCDEFGHIJKLMNOPQRSTUVWXY9"
OIDC = "oidc--main"
REFUSED = "passkey_sign_in_failed"
PASSWORD = "password123"
PASSKEY_METHOD = SignInMethod(
    provider_id="passkey",
    provider_type="passkey",
    name="Passkey",
    icon="mdi-fingerprint",
    requires_redirect=True,
)


@pytest.fixture(autouse=True)
def _remote_id(auth_manager: AuthenticationManager) -> None:
    """Give the server a Remote ID, without a certificate."""
    auth_manager.webserver.remote_access._remote_id = REMOTE_ID


async def _add_passkey(
    auth: AuthenticationManager,
    user: User,
    transport: AuthTransport = AuthTransport.DIRECT,
    sign_count: int = 0,
) -> SoftAuthenticator:
    """
    Add a passkey to a user and return its authenticator.

    :param auth: The authentication manager.
    :param user: The user.
    :param transport: How the client reaches the server.
    :param sign_count: The signature counter of the authenticator.
    """
    authenticator = SoftAuthenticator(sign_count)
    started = await auth.passkeys.start_registration(user, transport)
    credential = authenticator.create(started["options"], _origin(transport))
    await auth.passkeys.finish_registration(user, started["challenge_id"], credential)
    return authenticator


def _origin(transport: AuthTransport) -> str:
    """
    Return the origin of the page a client shows.

    :param transport: How the client reaches the server.
    """
    return APP_ORIGIN if transport is AuthTransport.REMOTE else ORIGIN


def _remote_challenge(options: dict[str, Any], remote_id: str = REMOTE_ID) -> dict[str, Any]:
    """
    Return the client data of a remote app: the challenge tied to a server.

    :param options: The options of the server.
    :param remote_id: The Remote ID of the server.
    """
    digest = hashlib.sha256(websafe_decode(options["challenge"]) + remote_id.encode()).digest()
    return {"challenge": websafe_encode(digest)}


async def _assert_refused(
    auth: AuthenticationManager, challenge_id: str, credential: dict[str, Any], reason: str
) -> None:
    """
    Check that a sign-in is refused with the one error every refusal gets.

    :param auth: The authentication manager.
    :param challenge_id: The challenge_id to answer.
    :param credential: The answer.
    :param reason: The reason in the log.
    """
    with (
        patch.object(auth.logger, "warning") as log,
        pytest.raises(AuthenticationFailed) as excinfo,
    ):
        await auth.passkeys.finish_sign_in(challenge_id, credential)
    assert excinfo.value.translation_key == REFUSED
    assert "does not belong to an account on this server" in str(excinfo.value)
    assert reason in str(log.call_args.args[1])


def _load_provider(auth: AuthenticationManager, instance_id: str = OIDC) -> MagicMock:
    """
    Load an auth provider that signs in through the browser.

    :param auth: The authentication manager.
    :param instance_id: The instance id, which is its sign-in method id too.
    """
    provider = MagicMock(spec=AuthProvider)
    provider.instance_id = provider.sign_in_method_id = instance_id
    provider.sign_in_label = "Company login"
    provider.login_provider_type = "oidc"
    provider.available = provider.sign_in_available = provider.requires_redirect = True
    provider.unloading = False
    provider.get_sign_in_method.return_value = SignInMethod(
        provider_id=instance_id, provider_type="oidc", name="Company login", icon="mdi-login"
    )
    auth.mass._providers[instance_id] = provider
    return provider


async def _link(auth: AuthenticationManager, user: User) -> str:
    """
    Link an identity to a user and return its identity_id.

    :param auth: The authentication manager.
    :param user: The user.
    """
    await auth.identities.add_identity(
        user.user_id, OIDC, ExternalIdentity(AuthProviderType.OIDC, "https://idp", user.username)
    )
    (stored,) = await auth.identities.get_user_identities(user.user_id)
    return stored.identity_id


@pytest.fixture
def commands(auth_manager: AuthenticationManager) -> AuthenticationManager:
    """
    Return the authentication manager with the sign-in commands on the API.

    :param auth_manager: The authentication manager.
    """
    commands: tuple[Any, ...] = (
        auth_manager.start_passkey_sign_in,
        auth_manager.finish_passkey_sign_in,
        auth_manager.get_providers,
        auth_manager.login,
    )
    for command in commands:
        auth_manager.mass.register_api_command(
            command.api_cmd,
            command,
            authenticated=command.api_authenticated,
            required_scope=command.api_required_scope,
        )
    return auth_manager


@pytest.mark.parametrize("transport", [AuthTransport.DIRECT, AuthTransport.REMOTE])
async def test_a_user_signs_in(commands: AuthenticationManager, transport: AuthTransport) -> None:
    """
    A client that is not signed in gets the answer of auth/login for a passkey.

    :param transport: How the client reaches the server.
    """
    user = await commands.create_user_with_api("anna", PASSWORD, display_name="Anna")
    await _add_passkey(commands, await commands.create_user(username="ben"), transport)
    authenticator = await _add_passkey(commands, user, transport)
    before = utc()

    started = await _send(commands, None, "auth/passkey/login/options", transport)
    options = started["result"]["options"]
    client_data = _remote_challenge(options) if transport is AuthTransport.REMOTE else {}
    # the client may have reconnected meanwhile
    answer = await _send(
        commands,
        None,
        "auth/passkey/login/verify",
        transport,
        challenge_id=started["result"]["challenge_id"],
        credential=authenticator.get(options, _origin(transport), client_data=client_data),
        device_name="Phone",
    )

    assert options["rpId"] == (APP_RP_ID if transport is AuthTransport.REMOTE else RP_ID)
    assert options["userVerification"] == "required"
    assert options["timeout"] == 300_000
    assert not options.get("allowCredentials")
    result = answer["result"]
    password = (await _send(commands, None, "auth/login", username="anna", password=PASSWORD))[
        "result"
    ]
    token, _ = result.pop("access_token"), password.pop("access_token")
    assert result == password
    assert result == {
        "success": True,
        "user": {
            "user_id": user.user_id,
            "username": "anna",
            "display_name": "Anna",
            "role": "user",
            "has_password": True,
        },
    }
    signed_in = await commands.authenticate_with_token(token)
    assert signed_in is not None
    assert signed_in.user_id == user.user_id
    tokens = await commands.database.get_rows("auth_tokens", {"user_id": user.user_id})
    assert {row["name"]: row["is_long_lived"] for row in tokens} == {
        "Phone": 0,
        "WebSocket Session - anna": 0,
    }
    (passkey,) = await commands.passkeys.list_passkeys(user.user_id)
    assert passkey.last_used_at is not None
    assert passkey.last_used_at >= before


async def test_an_answer_over_remote_access_counts_for_one_server(
    auth_manager: AuthenticationManager,
) -> None:
    """The browser signs the challenge together with the Remote ID of this server."""
    user = await auth_manager.create_user(username="anna")
    authenticator = await _add_passkey(auth_manager, user, AuthTransport.REMOTE)

    for remote_id in (None, REMOTE_ID.replace("9", "8"), REMOTE_ID.lower(), REMOTE_ID):
        started = auth_manager.passkeys.start_sign_in(AuthTransport.REMOTE)
        options = started["options"]
        client_data = _remote_challenge(options, remote_id) if remote_id else {}
        credential = authenticator.get(options, APP_ORIGIN, client_data=client_data)
        if remote_id == REMOTE_ID:
            signed_in = await auth_manager.passkeys.finish_sign_in(
                started["challenge_id"], credential
            )
            assert signed_in.user_id == user.user_id
        else:
            await _assert_refused(
                auth_manager, started["challenge_id"], credential, "Wrong challenge"
            )


async def test_the_remote_challenge_has_a_fixed_form() -> None:
    """The value a client has to sign, worked out by hand for one challenge."""
    assert passkeys.get_remote_challenge(bytes(range(32)), REMOTE_ID) == (
        hashlib.sha256(bytes(range(32)) + b"ABCDEFGHIJKLMNOPQRSTUVWXY9").digest()
    )


@pytest.mark.parametrize(
    ("origin", "changes", "reason"),
    [
        ("https://ma.example.com", {}, "Invalid origin"),
        (APP_ORIGIN, {}, "Invalid origin"),
        (ORIGIN, {"rp_id": APP_RP_ID}, "Wrong RP ID"),
        (ORIGIN, {"flags": GET_FLAGS & ~USER_VERIFIED}, "User verification required"),
        (ORIGIN, {"client_data": {"type": "webauthn.create"}}, "Incorrect type"),
        (ORIGIN, {"client_data": {"challenge": websafe_encode(bytes(32))}}, "Wrong challenge"),
        (
            ORIGIN,
            {"client_data": {"crossOrigin": True, "topOrigin": "https://example.org"}},
            "Invalid top origin",
        ),
    ],
)
async def test_an_answer_that_does_not_fit_is_refused(
    auth_manager: AuthenticationManager, origin: str, changes: dict[str, Any], reason: str
) -> None:
    """
    What the browser signed has to match what the server asked for.

    :param origin: The origin the browser signs.
    :param changes: What else differs from a good answer.
    :param reason: The reason in the log.
    """
    user = await auth_manager.create_user(username="anna")
    authenticator = await _add_passkey(auth_manager, user)
    started = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)
    credential = authenticator.get(started["options"], origin, **changes)

    await _assert_refused(auth_manager, started["challenge_id"], credential, reason)

    # the refused answer used the challenge up and did not count as a use of the passkey
    good = authenticator.get(started["options"], ORIGIN)
    await _assert_refused(auth_manager, started["challenge_id"], good, "unknown, used or expired")
    (passkey,) = await auth_manager.passkeys.list_passkeys(user.user_id)
    assert passkey.last_used_at is None


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"signature": websafe_encode(b"x" * 70)}, "Invalid signature"),
        ({"userHandle": None}, "does not name the user"),
        ({"userHandle": ""}, "does not name the user"),
        ({"userHandle": websafe_encode(b"somebody")}, "does not name the user"),
        ({"userHandle": "é"}, ""),
        ({"authenticatorData": "AAAA"}, ""),
        ({"clientDataJSON": None}, ""),
    ],
)
async def test_an_answer_with_another_response_is_refused(
    auth_manager: AuthenticationManager, changes: dict[str, Any], reason: str
) -> None:
    """
    The signature and the user handle are checked, and an answer has to be readable.

    :param changes: The members of the response that are replaced.
    :param reason: The reason in the log.
    """
    user = await auth_manager.create_user(username="anna")
    authenticator = await _add_passkey(auth_manager, user)
    started = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)
    credential = authenticator.get(started["options"], ORIGIN)
    credential["response"].update(changes)

    await _assert_refused(auth_manager, started["challenge_id"], credential, reason)


async def test_the_user_handle_of_another_user_is_refused(
    auth_manager: AuthenticationManager,
) -> None:
    """The passkey decides who signs in, and the answer has to agree."""
    user = await auth_manager.create_user(username="anna")
    other = await auth_manager.create_user(username="ben")
    authenticator = await _add_passkey(auth_manager, user)
    authenticator.user_handle = websafe_encode(other.user_id.encode())
    started = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)

    await _assert_refused(
        auth_manager,
        started["challenge_id"],
        authenticator.get(started["options"], ORIGIN),
        "does not name the user",
    )


async def test_an_unknown_passkey_is_refused(auth_manager: AuthenticationManager) -> None:
    """A passkey signs in on the address it was made for only, and while the server has it."""
    user = await auth_manager.create_user(username="anna")
    elsewhere = await _add_passkey(auth_manager, user, AuthTransport.REMOTE)
    removed = await _add_passkey(auth_manager, user)
    await auth_manager.passkeys.delete_passkey(
        user.user_id, websafe_encode(removed.credential_id), keep_last=False
    )
    stranger = SoftAuthenticator()
    stranger.user_handle = removed.user_handle

    for authenticator in (elsewhere, removed, stranger):
        started = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)
        credential = authenticator.get(started["options"], ORIGIN)
        await _assert_refused(auth_manager, started["challenge_id"], credential, "not known")


async def test_a_sign_in_challenge_is_used_once_and_expires(
    auth_manager: AuthenticationManager,
) -> None:
    """An answer counts once, within five minutes."""
    user = await auth_manager.create_user(username="anna")
    authenticator = await _add_passkey(auth_manager, user)
    with patch.object(passkeys, "time") as clock:
        clock.monotonic.return_value = 1000.0
        started = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)
        late = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)
        credential = authenticator.get(started["options"], ORIGIN)

        clock.monotonic.return_value = 1299.0
        assert await auth_manager.passkeys.finish_sign_in(started["challenge_id"], credential)
        await _assert_refused(auth_manager, started["challenge_id"], credential, "used")

        clock.monotonic.return_value = 1300.0
        credential = authenticator.get(late["options"], ORIGIN)
        await _assert_refused(auth_manager, late["challenge_id"], credential, "expired")


async def test_a_challenge_is_for_one_purpose(auth_manager: AuthenticationManager) -> None:
    """A registration can not be finished as a sign-in, nor the other way round."""
    user = await auth_manager.create_user(username="anna")
    authenticator = await _add_passkey(auth_manager, user)
    registration = await auth_manager.passkeys.start_registration(user, AuthTransport.DIRECT)
    options = {**registration["options"], "rpId": RP_ID}
    await _assert_refused(
        auth_manager, registration["challenge_id"], authenticator.get(options, ORIGIN), "unknown"
    )

    sign_in = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)
    new = SoftAuthenticator().create(
        {**registration["options"], "challenge": sign_in["options"]["challenge"]}, ORIGIN
    )
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.passkeys.finish_registration(user, sign_in["challenge_id"], new)
    assert excinfo.value.translation_key == "passkey_registration_failed"


@pytest.mark.parametrize(
    ("stored", "given", "accepted"),
    [
        (0, 0, True),
        (0, 1, True),
        (5, 6, True),
        (5, 5, False),
        (5, 4, False),
        (5, 0, False),
    ],
)
async def test_the_signature_counter_goes_up(
    auth_manager: AuthenticationManager, stored: int, given: int, accepted: bool
) -> None:
    """
    A counter that is in use has to be higher than the last one, which is stored.

    :param stored: The counter at the registration.
    :param given: The counter of the sign-in.
    :param accepted: Whether the sign-in is accepted.
    """
    user = await auth_manager.create_user(username="anna")
    authenticator = await _add_passkey(auth_manager, user, sign_count=stored)
    authenticator.sign_count = given
    started = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)
    credential = authenticator.get(started["options"], ORIGIN)

    if accepted:
        assert await auth_manager.passkeys.finish_sign_in(started["challenge_id"], credential)
    else:
        await _assert_refused(auth_manager, started["challenge_id"], credential, "counter")

    (row,) = await auth_manager.database.get_rows("webauthn_credentials")
    assert row["sign_count"] == (given if accepted else stored)


async def test_a_disabled_or_missing_user_is_refused(auth_manager: AuthenticationManager) -> None:
    """A disabled user is told so, a passkey whose user is gone is refused like any other."""
    set_current_user(await auth_manager.create_user(username="admin", role=UserRole.ADMIN))
    user = await auth_manager.create_user(username="anna")
    authenticator = await _add_passkey(auth_manager, user)
    await auth_manager.disable_user(user.user_id)
    started = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)

    answer = await auth_manager.finish_passkey_sign_in(
        started["challenge_id"], authenticator.get(started["options"], ORIGIN)
    )

    assert isinstance(answer, AuthFailure)
    assert answer.translation_key == "user_account_disabled"

    await auth_manager.database.delete("users", {"user_id": user.user_id})
    started = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)
    credential = authenticator.get(started["options"], ORIGIN)
    await _assert_refused(auth_manager, started["challenge_id"], credential, "does not exist")


@pytest.mark.parametrize("transport", [AuthTransport.DIRECT, AuthTransport.INGRESS])
async def test_a_connection_without_passkeys_starts_no_sign_in(
    auth_manager: AuthenticationManager, transport: AuthTransport
) -> None:
    """
    There is nothing to sign in with where a passkey can not work.

    :param transport: How the client reaches the server.
    """
    _set_external_url(auth_manager, None)

    with pytest.raises(InvalidDataError) as excinfo:
        auth_manager.passkeys.start_sign_in(transport)

    assert excinfo.value.translation_key == "passkey_requires_public_url"


async def test_failed_sign_ins_are_throttled_per_connection(
    auth_manager: AuthenticationManager,
) -> None:
    """After repeated failures a connection has to wait, and its challenge stays valid."""
    user = await auth_manager.create_user(username="anna")
    authenticator = await _add_passkey(auth_manager, user)

    async def _fail() -> str | None:
        answer = await auth_manager.finish_passkey_sign_in("unknown", {})
        assert isinstance(answer, AuthFailure)
        return answer.translation_key

    async def _sign_in() -> dict[str, Any] | AuthFailure:
        return await auth_manager.finish_passkey_sign_in(
            started["challenge_id"], authenticator.get(started["options"], ORIGIN)
        )

    try:
        set_current_client_id("connection-b")
        assert [await _fail() for _ in range(2)] == [REFUSED] * 2
        set_current_client_id("connection-a")
        assert [await _fail() for _ in range(4)] == [REFUSED] * 3 + ["rate_limited"]
        started = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)
        assert isinstance(await _sign_in(), AuthFailure)

        set_current_client_id("connection-b")
        assert isinstance(await _sign_in(), dict)
        # the success cleared the earlier failures
        assert [await _fail() for _ in range(3)] == [REFUSED] * 3
    finally:
        set_current_client_id(None)


async def test_each_kind_of_challenge_has_its_own_limit(
    auth_manager: AuthenticationManager,
) -> None:
    """Open sign-ins do not keep a user from adding a passkey, nor the other way round."""
    user = await auth_manager.create_user(username="anna")
    manager = auth_manager.passkeys
    for _ in range(passkeys.MAX_CHALLENGES):
        manager.start_sign_in(AuthTransport.DIRECT)
    with pytest.raises(RateLimited):
        manager.start_sign_in(AuthTransport.DIRECT)

    for _ in range(passkeys.MAX_CHALLENGES):
        await manager.start_registration(user, AuthTransport.DIRECT)
    with pytest.raises(RateLimited):
        await manager.start_registration(user, AuthTransport.DIRECT)

    manager._challenges.clear()
    for _ in range(passkeys.MAX_CHALLENGES):
        await manager.start_registration(user, AuthTransport.DIRECT)
    assert manager.start_sign_in(AuthTransport.DIRECT)


async def test_the_login_page_offers_a_passkey_that_works_there(
    commands: AuthenticationManager,
) -> None:
    """The method is first in the list when an enabled user has a passkey for the connection."""
    admin = await commands.create_user(username="admin", role=UserRole.ADMIN)
    user = await commands.create_user(username="anna")
    _load_provider(commands)

    async def _offered(transport: AuthTransport = AuthTransport.DIRECT) -> list[str]:
        answer = await _send(commands, None, "auth/signin_methods", transport)
        return [method["provider_id"] for method in answer["result"]["methods"]]

    assert await _offered() == [OIDC]

    await _add_passkey(commands, user)

    assert await _offered() == ["passkey", OIDC]
    assert (await commands.get_sign_in_options()).methods[0] == PASSKEY_METHOD
    assert await _offered(AuthTransport.REMOTE) == [OIDC]
    # over Remote Access no page of this server can sign in with it
    await _add_passkey(commands, user, AuthTransport.REMOTE)
    answer = await _send(commands, None, "auth/signin_methods", AuthTransport.REMOTE)
    assert answer["result"]["methods"][0]["provider_id"] == "passkey"
    assert answer["result"]["methods"][0]["requires_redirect"] is False
    assert await _offered(AuthTransport.INGRESS) == [OIDC]
    listed = (await _send(commands, None, "auth/providers"))["result"]
    assert [entry["provider_id"] for entry in listed] == ["builtin", OIDC]

    set_current_user(admin)
    await commands.disable_user(user.user_id)
    assert await _offered() == [OIDC]
    set_current_user(admin)
    await commands.enable_user(user.user_id)
    _set_external_url(commands, "https://other.example.com")
    assert await _offered() == [OIDC]


async def test_the_passkey_method_is_not_an_auth_provider(
    auth_manager: AuthenticationManager,
) -> None:
    """Its id opens nothing by itself and takes no credentials."""
    await _add_passkey(auth_manager, await auth_manager.create_user(username="anna"))

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_policy(True, "passkey")
    assert excinfo.value.translation_key == "policy_auto_launch_invalid"
    assert isinstance(await auth_manager.login(provider_id="passkey"), AuthFailure)


@pytest.mark.parametrize("reserved", ["passkey", "password", "builtin"])
async def test_an_auth_provider_can_not_take_an_id_of_the_server(
    auth_manager: AuthenticationManager, reserved: str
) -> None:
    """
    An auth provider with the id of a sign-in of the server itself is not offered.

    :param reserved: The id.
    """
    _load_provider(auth_manager, reserved)
    _load_provider(auth_manager)

    assert [one.instance_id for one in auth_manager.list_auth_providers()] == [OIDC]
    assert auth_manager.get_auth_provider(reserved) is None
    assert auth_manager.get_sign_in_method_id(reserved) is None


async def test_a_usable_passkey_is_a_login_method(auth_manager: AuthenticationManager) -> None:
    """It is listed once, after the password, for as long as the server has its address."""
    _load_provider(auth_manager)
    everything = await auth_manager.create_user_with_api("everything", PASSWORD)
    await _link(auth_manager, everything)
    await _add_passkey(auth_manager, everything)
    await _add_passkey(auth_manager, everything)
    only = await auth_manager.create_user(username="only")
    await _add_passkey(auth_manager, only)
    remote = await auth_manager.create_user(username="remote")
    await _add_passkey(auth_manager, remote, AuthTransport.REMOTE)

    async def _methods() -> list[list[str]]:
        listed = {user.user_id: user.login_methods for user in await auth_manager.list_users()}
        for user_id, methods in listed.items():
            info = await auth_manager.get_user_info(user_id)
            assert info is not None
            assert info.login_methods == methods
        return [listed[user.user_id] for user in (everything, only, remote)]

    assert await _methods() == [["password", "passkey", OIDC], ["passkey"], []]

    auth_manager.webserver.remote_access._enabled = True
    _set_external_url(auth_manager, None)
    assert await _methods() == [["password", OIDC], [], ["passkey"]]


async def test_a_user_keeps_a_passkey_or_an_identity(auth_manager: AuthenticationManager) -> None:
    """Either can be removed while the other one signs in, the last one can not."""
    _load_provider(auth_manager)
    user = await auth_manager.create_user(username="anna")
    set_current_user(user)
    passkey_id = websafe_encode((await _add_passkey(auth_manager, user)).credential_id)

    async def _assert_last(removal: Any) -> None:
        with pytest.raises(InvalidDataError) as excinfo:
            await removal
        assert excinfo.value.translation_key == "last_sign_in_method"

    await _assert_last(auth_manager.delete_passkey(passkey_id))

    identity_id = await _link(auth_manager, user)
    await auth_manager.delete_passkey(passkey_id, user.user_id)
    assert await auth_manager.get_passkeys() == []
    await _assert_last(auth_manager.unlink_identity(identity_id))

    first, second = [
        websafe_encode((await _add_passkey(auth_manager, user)).credential_id) for _ in range(2)
    ]
    # one that is not usable is no way in
    _set_external_url(auth_manager, None)
    await _assert_last(auth_manager.unlink_identity(identity_id))
    _set_external_url(auth_manager, ORIGIN)
    await auth_manager.unlink_identity(identity_id)
    await auth_manager.delete_passkey(first)
    await _assert_last(auth_manager.delete_passkey(second))


async def test_a_lasting_password_is_another_way_in(auth_manager: AuthenticationManager) -> None:
    """A passkey can be removed while a password signs the user in, by the stored setting."""
    admin = await auth_manager.create_user_with_api("admin", PASSWORD, role=UserRole.ADMIN)
    user = await auth_manager.create_user_with_api("anna", PASSWORD)
    await _add_passkey(auth_manager, admin)
    set_current_user(user)
    only = websafe_encode((await _add_passkey(auth_manager, user)).credential_id)
    await auth_manager.delete_passkey(only)
    assert await auth_manager.get_passkeys() == []

    only = websafe_encode((await _add_passkey(auth_manager, user)).credential_id)
    await auth_manager.update_policy(False, None)
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.delete_passkey(only)
    assert excinfo.value.translation_key == "last_sign_in_method"

    # an administrator may remove the last one of another user
    set_current_user(admin)
    await auth_manager.delete_passkey(only, user.user_id)
    assert await auth_manager.get_passkeys(user.user_id) == []


@pytest.mark.parametrize("role", [UserRole.GUEST, UserRole.SERVICE])
async def test_a_role_change_keeps_the_passkey(
    auth_manager: AuthenticationManager, role: UserRole
) -> None:
    """
    A user who gets a role that can not add a passkey still signs in with the one it has.

    :param role: The new role of the user.
    """
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    user = await auth_manager.create_user(username="anna")
    authenticator = await _add_passkey(auth_manager, user)

    assert await auth_manager.update_user_role(user.user_id, role, admin)

    started = auth_manager.passkeys.start_sign_in(AuthTransport.DIRECT)
    credential = authenticator.get(started["options"], ORIGIN)
    signed_in = await auth_manager.passkeys.finish_sign_in(started["challenge_id"], credential)
    assert (signed_in.user_id, signed_in.role) == (user.user_id, role)


async def test_an_added_or_removed_passkey_tells_the_clients(
    auth_manager: AuthenticationManager,
) -> None:
    """The event of the sign-in methods fires for both, not for a rename or a refusal."""
    events: list[Any] = []
    auth_manager.mass.subscribe(events.append, EventType.AUTH_SIGNIN_METHODS_UPDATED)
    user = await auth_manager.create_user_with_api("anna", PASSWORD)
    set_current_user(user)

    passkey_id = websafe_encode((await _add_passkey(auth_manager, user)).credential_id)
    # an event reaches its listeners in the next round of the loop
    await asyncio.sleep(0)
    assert len(events) == 1

    await auth_manager.rename_passkey(passkey_id, "Phone")
    with pytest.raises(InvalidDataError):
        await auth_manager.delete_passkey("unknown")
    await asyncio.sleep(0)
    assert len(events) == 1

    await auth_manager.delete_passkey(passkey_id)
    await asyncio.sleep(0)
    assert len(events) == 2


async def test_removing_a_passkey_and_an_identity_at_once_leaves_a_way_in(
    auth_manager: AuthenticationManager,
) -> None:
    """Both removals share one lock, so one of the two is refused."""
    _load_provider(auth_manager)
    user = await auth_manager.create_user(username="anna")
    passkey_id = websafe_encode((await _add_passkey(auth_manager, user)).credential_id)
    identity_id = await _link(auth_manager, user)
    set_current_user(user)

    results = await asyncio.gather(
        auth_manager.delete_passkey(passkey_id),
        auth_manager.unlink_identity(identity_id),
        return_exceptions=True,
    )

    assert sum(isinstance(result, InvalidDataError) for result in results) == 1
    assert len(await auth_manager.get_passkeys()) + len(await auth_manager.get_identities()) == 1


async def test_an_administrator_with_a_passkey_lets_passwords_be_switched_off(
    auth_manager: AuthenticationManager,
) -> None:
    """The policy holds while that passkey is usable, else passwords work again for everyone."""
    admin = await auth_manager.create_user_with_api("admin", PASSWORD, role=UserRole.ADMIN)
    user = await auth_manager.create_user_with_api("anna", PASSWORD)
    await _add_passkey(auth_manager, user)
    assert not (await auth_manager.get_policy()).can_disable_password_login
    await _add_passkey(auth_manager, admin)

    policy = await auth_manager.update_policy(False, None)

    assert policy.can_disable_password_login
    assert policy.cannot_disable_reason is None
    refused = await auth_manager.login("anna", PASSWORD)
    assert isinstance(refused, AuthFailure)
    assert refused.translation_key == "password_login_disabled"

    _set_external_url(auth_manager, None)
    assert isinstance(await auth_manager.login("anna", PASSWORD), dict)
    assert (await auth_manager.get_policy()).cannot_disable_reason == "policy_no_admin_identity"

    _set_external_url(auth_manager, ORIGIN)
    assert isinstance(await auth_manager.login("anna", PASSWORD), AuthFailure)
