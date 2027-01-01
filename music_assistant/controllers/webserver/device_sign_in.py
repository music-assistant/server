"""Signing in a device without a keyboard, by a user who approves it on another device."""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from music_assistant_models.auth import DeviceSignIn, DeviceSignInRequest
from music_assistant_models.errors import InsufficientPermissions, InvalidDataError, RateLimited

from music_assistant.controllers.webserver.helpers.auth_providers import (
    AuthFailure,
    LoginRateLimiter,
)
from music_assistant.controllers.webserver.helpers.login_flow import SHORT_CODE_CHARSET
from music_assistant.controllers.webserver.identities import can_have_identities
from music_assistant.helpers.guest_access import build_web_app_url

if TYPE_CHECKING:
    from music_assistant_models.auth import User

    from music_assistant.controllers.webserver.auth import AuthenticationManager

# Seconds a user has to approve a sign-in, and how many may be open at once
DEVICE_SIGN_IN_TTL: Final = 600
MAX_DEVICE_SIGN_INS: Final = 100
# Seconds a device waits between two polls
DEVICE_POLL_INTERVAL: Final = 2
USER_CODE_LENGTH: Final = 8
DEVICE_NAME_MAX_LENGTH: Final = 64


class DeviceSignInStatus(StrEnum):
    """What a device is told about its sign-in."""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"


@dataclass
class DeviceSignInFailure(AuthFailure):
    """The answer to a device that is not signed in and can stop asking."""

    status: DeviceSignInStatus = DeviceSignInStatus.DENIED


@dataclass
class PendingDeviceSignIn:
    """A sign-in that a device started and that is not completed yet."""

    user_code: str
    device_name: str
    expires_at: float  # monotonic
    status: DeviceSignInStatus = DeviceSignInStatus.PENDING
    approved_by: str | None = None  # the user_id of the user the device is signed in as


class DeviceSignInManager:
    """Keeps the sign-ins that devices started until a user decided and the device knows."""

    def __init__(self, auth: AuthenticationManager) -> None:
        """
        Initialize the device sign-in manager.

        :param auth: The authentication manager that holds the users.
        """
        self._auth = auth
        self._sign_ins: dict[str, PendingDeviceSignIn] = {}  # by device code
        self._user_code_limiter = LoginRateLimiter(subject="user")

    def start(self, device_name: str) -> DeviceSignIn:
        """
        Start the sign-in of a device.

        :param device_name: The name of the device, which the user who approves it gets to see.
        :raises InvalidDataError: If the name is not valid.
        :raises RateLimited: If too many sign-ins of devices are open.
        """
        device_name = _validate_device_name(device_name)
        now = time.monotonic()
        # anyone can start a sign-in, so new ones are refused while the limit is reached
        for expired in [key for key, one in self._sign_ins.items() if one.expires_at <= now]:
            del self._sign_ins[expired]
        if len(self._sign_ins) >= MAX_DEVICE_SIGN_INS:
            raise RateLimited("Too many sign-ins of devices are pending")
        device_code = secrets.token_urlsafe(32)
        user_code = "".join(secrets.choice(SHORT_CODE_CHARSET) for _ in range(USER_CODE_LENGTH))
        self._sign_ins[device_code] = PendingDeviceSignIn(
            user_code, device_name, expires_at=now + DEVICE_SIGN_IN_TTL
        )
        return DeviceSignIn(
            device_code=device_code,
            user_code=user_code,
            verification_url=build_web_app_url(self._auth.mass, f"user_code={user_code}"),
            expires_in=DEVICE_SIGN_IN_TTL,
            interval=DEVICE_POLL_INTERVAL,
        )

    def poll(self, device_code: str) -> PendingDeviceSignIn | None:
        """
        Return the sign-in of a device, None when it is unknown or expired.

        One that was approved or denied is returned once.

        :param device_code: The device code that start returned.
        """
        sign_in = self._sign_ins.get(device_code)
        if sign_in is None:
            return None
        is_expired = sign_in.expires_at <= time.monotonic()
        if is_expired or sign_in.status is not DeviceSignInStatus.PENDING:
            del self._sign_ins[device_code]
        return None if is_expired else sign_in

    async def get_request(self, user: User, user_code: str) -> DeviceSignInRequest:
        """
        Return the sign-in that a user is asked to approve.

        :param user: The user.
        :param user_code: The user code, in any case and with any spaces or dashes in it.
        :raises InsufficientPermissions: If the user can not sign in a device.
        :raises InvalidDataError: If no sign-in with this code waits for a decision.
        :raises RateLimited: If the user gave too many wrong codes.
        """
        sign_in = await self._get_undecided(user, user_code)
        return DeviceSignInRequest(
            user_code=sign_in.user_code,
            device_name=sign_in.device_name,
            expires_in=int(sign_in.expires_at - time.monotonic()),
        )

    async def approve(self, user: User, user_code: str) -> None:
        """
        Let a device sign in as a user.

        :param user: The user.
        :param user_code: The user code, in any case and with any spaces or dashes in it.
        :raises InsufficientPermissions: If the user can not sign in a device.
        :raises InvalidDataError: If no sign-in with this code waits for a decision.
        :raises RateLimited: If the user gave too many wrong codes.
        """
        sign_in = await self._get_undecided(user, user_code)
        sign_in.status = DeviceSignInStatus.APPROVED
        sign_in.approved_by = user.user_id
        self._auth.logger.info(
            "User '%s' approved the sign-in of device '%s'", user.username, sign_in.device_name
        )

    async def deny(self, user: User, user_code: str) -> None:
        """
        Refuse the sign-in of a device.

        :param user: The user.
        :param user_code: The user code, in any case and with any spaces or dashes in it.
        :raises InsufficientPermissions: If the user can not sign in a device.
        :raises InvalidDataError: If no sign-in with this code waits for a decision.
        :raises RateLimited: If the user gave too many wrong codes.
        """
        sign_in = await self._get_undecided(user, user_code)
        sign_in.status = DeviceSignInStatus.DENIED
        self._auth.logger.info(
            "User '%s' denied the sign-in of device '%s'", user.username, sign_in.device_name
        )

    async def _get_undecided(self, user: User, user_code: str) -> PendingDeviceSignIn:
        """
        Return the sign-in with a user code, if a user may decide on it.

        :param user: The user.
        :param user_code: The user code as the user gave it.
        :raises InsufficientPermissions: If the user can not sign in a device.
        :raises InvalidDataError: If no sign-in with this code waits for a decision.
        :raises RateLimited: If the user gave too many wrong codes.
        """
        if not can_have_identities(user):
            raise InsufficientPermissions("This user can not sign in a device")
        allowed, remaining_delay = await self._user_code_limiter.check_rate_limit(user.user_id)
        if not allowed:
            raise RateLimited(
                f"Too many failed attempts. Please try again in {remaining_delay} seconds."
            )
        user_code = "".join(user_code.split()).replace("-", "").upper()
        now = time.monotonic()
        for sign_in in self._sign_ins.values():
            if (
                sign_in.user_code == user_code
                and sign_in.status is DeviceSignInStatus.PENDING
                and sign_in.expires_at > now
            ):
                # does not clear the wrong codes: any user can start a sign-in to have a right one
                return sign_in
        await self._user_code_limiter.record_failed_attempt(user.user_id)
        raise InvalidDataError(
            "This code is not correct, has expired or was already used",
            translation_key="device_sign_in_code_invalid",
        )


def _validate_device_name(device_name: str) -> str:
    """
    Return the name of a device on one line, without surrounding whitespace.

    :param device_name: The name as given.
    :raises InvalidDataError: If the name is empty or too long.
    """
    device_name = " ".join(device_name.split())
    if not device_name or len(device_name) > DEVICE_NAME_MAX_LENGTH:
        raise InvalidDataError(
            f"A device name must be between 1 and {DEVICE_NAME_MAX_LENGTH} characters long",
            translation_key="device_name_invalid",
            translation_args=[DEVICE_NAME_MAX_LENGTH],
        )
    return device_name
