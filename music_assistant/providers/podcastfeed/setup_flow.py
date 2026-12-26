"""Setup flow for the Podcast RSS Feed provider."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import podcastparser
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    ProviderUnavailableError,
)

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME
from music_assistant.helpers.podcast_parsers import refresh_cached_podcast
from music_assistant.models.setup_flow import SetupFlowError
from music_assistant.providers.podcastfeed import CONF_FEED_URL
from music_assistant.providers.podcastfeed.helpers import build_feed_authorization

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession

# the password is never sent back to the form, so it is left out of the prefill
_PREFILLED_ENTRIES = (
    ConfigEntry(key=CONF_FEED_URL, type=ConfigEntryType.STRING, required=True),
    ConfigEntry(key=CONF_USERNAME, type=ConfigEntryType.STRING, required=False),
)
_PASSWORD_ENTRY = ConfigEntry(key=CONF_PASSWORD, type=ConfigEntryType.SECURE_STRING, required=False)


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: collect the feed URL and its optional login, then create the provider."""
    errors: dict[str, str | SetupFlowError] | None = None
    setup_data = dict(session.context.setup_data)
    while True:
        entries = [
            *(
                replace(entry, value=setup_data.get(entry.key, entry.value))
                for entry in _PREFILLED_ENTRIES
            ),
            _PASSWORD_ENTRY,
        ]
        submitted = await session.form(entries, step_id="user", errors=errors, last_step=True)
        error = _apply_submitted_values(setup_data, submitted) or _validate_setup_data(setup_data)
        if error:
            errors = {"base": error}
            continue
        if error := await _check_changed_login(session, setup_data):
            errors = {"base": error}
            continue
        try:
            await session.finish(setup_data)
            return
        except SetupFlowError as err:
            errors = {"base": err}


def _apply_submitted_values(setup_data: dict[str, Any], submitted: dict[str, Any]) -> str | None:
    """
    Merge the submitted form values into the setup data and return why they need another look.

    A blank password keeps the stored one while the feed stays on the same site, so
    reconfiguring the feed does not need the password again. Clearing the username removes
    the login.

    The reason is an error slug from the provider's strings, None when there is none.

    :param setup_data: The setup data collected so far, updated in place.
    :param submitted: The values the user submitted.
    """
    password = submitted.get(CONF_PASSWORD)
    previous_site = _feed_site(setup_data)
    setup_data.update({key: value for key, value in submitted.items() if key != CONF_PASSWORD})
    if password:
        setup_data[CONF_PASSWORD] = password
    # a reconfigure keeps every stored key it is not given, so the login is cleared, not dropped
    if not setup_data.get(CONF_USERNAME):
        setup_data[CONF_USERNAME] = None
        setup_data[CONF_PASSWORD] = None
    elif not password and setup_data.get(CONF_PASSWORD) and _feed_site(setup_data) != previous_site:
        # the stored password was given for the previous site, so another one never gets it
        setup_data[CONF_PASSWORD] = None
        return "password_needed_for_new_site"
    return None


def _feed_site(setup_data: dict[str, Any]) -> tuple[str, str]:
    """Return the protocol and the host with its port that a feed url points to."""
    feed_url = podcastparser.normalize_feed_url(str(setup_data.get(CONF_FEED_URL, ""))) or ""
    parts = urlsplit(feed_url)
    return parts.scheme, parts.netloc.lower()


def _validate_setup_data(setup_data: dict[str, Any]) -> str | None:
    """
    Return why the setup data cannot be used, or None when it can.

    The reason is an error slug from the provider's strings.

    :param setup_data: The setup data to check.
    """
    # a login in the url would end up in the podcast's id and the cache
    if "@" in _feed_site(setup_data)[1]:
        return "login_in_feed_url"
    if ":" in str(setup_data.get(CONF_USERNAME) or ""):
        return "username_has_colon"
    return None


async def _check_changed_login(session: SetupSession, setup_data: dict[str, Any]) -> str | None:
    """Return why an existing feed cannot be read with its changed login, or None when it can."""
    stored = session.context.setup_data
    instance_id = session.context.instance_id
    if instance_id is None or all(
        (stored.get(key) or None) == (setup_data.get(key) or None)
        for key in (CONF_USERNAME, CONF_PASSWORD)
    ):
        # a new feed is read fresh when the provider loads, and an unchanged login was tried before
        return None
    feed_url = podcastparser.normalize_feed_url(str(setup_data.get(CONF_FEED_URL, "")))
    if feed_url is None:
        return None
    username = setup_data.get(CONF_USERNAME)
    password = setup_data.get(CONF_PASSWORD)
    # the cached feed would let the provider load without trying the new login
    try:
        await refresh_cached_podcast(
            mass=session.mass,
            provider_instance_id=instance_id,
            feed_url=feed_url,
            authorization=build_feed_authorization(
                str(username) if username else None,
                str(password) if password else None,
            ),
        )
    except LoginFailed as err:
        if err.translation_key != LoginFailed.translation_key:
            return err.translation_key
        return "login_rejected"
    except MediaNotFoundError, ProviderUnavailableError:
        return "feed_unavailable"
    return None
