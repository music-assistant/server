"""Helpers of the Podcast RSS feed provider for feeds behind a login."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urljoin

from aiohttp import BasicAuth, ClientError, ClientTimeout, encode_basic_auth, hdrs
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    ProviderUnavailableError,
)
from yarl import URL

from music_assistant.helpers.aiohttp_client import encoded_request_url

if TYPE_CHECKING:
    import aiohttp

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# an enclosure behind a login passes through trackers and a CDN before the audio, so its
# redirects are followed one hop at a time, up to this many
_MAX_STREAM_REDIRECTS = 10
_STREAM_RESOLVE_TIMEOUT = ClientTimeout(total=15)


def build_feed_authorization(
    feed_url: str, username: str | None, password: str | None
) -> str | None:
    """
    Return the Authorization header value for a feed's login, or None for a feed without one.

    A feed added with the login in its url keeps using that login.

    :param feed_url: The feed's url.
    :param username: The username from the setup, if any.
    :param password: The password from the setup, if any.
    """
    if username:
        return encode_basic_auth(username, password or "")
    if url_login := BasicAuth.from_url(URL(feed_url)):
        return encode_basic_auth(url_login.login, url_login.password)
    return None


async def resolve_login_protected_stream_url(
    *, session: aiohttp.ClientSession, url: str, authorization: str
) -> tuple[str, bool]:
    """
    Return the url to stream a login protected episode from.

    The login is only sent to the host that asks for it, never to the trackers and CDNs
    the episode passes through.

    :param session: The HTTP session to resolve the url with.
    :param url: The episode's enclosure url.
    :param authorization: Authorization header value holding the podcast's login.
    :returns: The url to stream from, and whether the login must be sent along with it.
    :raises LoginFailed: The host rejected the login.
    :raises MediaNotFoundError: The url redirects too often.
    :raises ProviderUnavailableError: The url could not be resolved right now.
    """
    # the errors raised here leave the url out, as a login protected link usually holds
    # the account name
    current_url = url
    login_sent = False
    for _ in range(_MAX_STREAM_REDIRECTS):
        try:
            async with session.get(
                encoded_request_url(current_url),
                headers={hdrs.AUTHORIZATION: authorization} if login_sent else None,
                allow_redirects=False,
                timeout=_STREAM_RESOLVE_TIMEOUT,
            ) as response:
                status = response.status
                location = response.headers.get(hdrs.LOCATION)
                challenge = response.headers.get(hdrs.WWW_AUTHENTICATE, "")
        except (ClientError, TimeoutError) as err:
            raise ProviderUnavailableError("Could not resolve the episode url") from err
        if status in _REDIRECT_STATUSES and location:
            next_url = urljoin(current_url, location)
            if login_sent and URL(next_url).origin() != URL(current_url).origin():
                # the host that checked the login hands out a link that works on its own,
                # so the rest of the chain is left to the stream reader without the login
                return next_url, False
            current_url = next_url
            continue
        if status == 401 and challenge.lower().startswith("basic"):
            if login_sent:
                raise LoginFailed("The podcast host rejected the username or password.")
            login_sent = True
            continue
        return current_url, login_sent
    raise MediaNotFoundError("The episode url redirects too often")
