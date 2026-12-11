"""Alexa player provider support for Music Assistant."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from typing import TYPE_CHECKING, Any, cast

import aiohttp
from aiohttp import BasicAuth
from alexapy import AlexaAPI, AlexaLogin
from alexapy.errors import AlexapyError
from music_assistant_models.config_entries import (
    ConfigEntry,
    ConfigValueOption,
)
from music_assistant_models.enums import (
    ConfigEntryType,
    IdentifierType,
    PlaybackState,
    PlayerFeature,
    ProviderFeature,
)
from music_assistant_models.errors import ActionUnavailable
from music_assistant_models.player import DeviceInfo, PlayerMedia

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME, PlaybackMethod
from music_assistant.helpers.util import lock
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.models.player_provider import PlayerProvider

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

CONF_URL = "url"
CONF_AUTH_SECRET = "secret"  # noqa: S105 - config key
CONF_API_BASIC_AUTH_USERNAME = "api_username"
CONF_API_BASIC_AUTH_PASSWORD = "api_password"  # noqa: S105 - config key
CONF_API_URL = "api_url"
CONF_ALEXA_LANGUAGE = "alexa_language"

ALEXA_LANGUAGE_COMMANDS = {
    "play_audio_de-DE": "sag music assistant spiele audio",
    "play_audio_en-CA": "ask music assistant to play audio",
    "play_audio_en-US": "ask music assistant to play audio",
    "play_audio_es-ES": "pídele a music assistant que reproduzca audio",
    "play_audio_fr-CA": "music assistant",
    "play_audio_fr-FR": "demande à music assistant de démarrer",
    "play_audio_it-IT": "chiedi a music assistant di riprodurre audio",
    "play_audio_pt-BR": "peça ao music assistant para reproduzir áudio",
    "play_audio_nl-NL": "speel music assistant",
    "play_audio_default": "ask music assistant to play audio",
}

SUPPORTED_FEATURES: set[ProviderFeature] = set()  # no special features supported (yet)

# Volume timings, in seconds.
VOLUME_SEND_DELAY = 0.5
VOLUME_POLL_INTERVAL_PLAYING = 5
VOLUME_POLL_INTERVAL_IDLE = 30
VOLUME_POLL_HOLD = 2
VOLUME_READ_MAX_AGE = 2
VOLUME_READ_TIMEOUT = 5
VOLUME_STEP_TIMEOUT = 10

# Alexa pauses skill audio for every voice request and resumes it on its own, so the Echo
# falls behind a clock started at play_media. While paused, poll this often too, so the
# position from the skill API (and the resume) shows up within seconds.
POSITION_POLL_INTERVAL = 5
# MA polls its players one after another, so an unreachable skill API is left alone for
# a while rather than holding up every poll round with a timeout per Echo.
PLAYBACK_STATE_RETRY_DELAY = 60

# AudioPlayer activity reported by the Echo. IDLE and FINISHED are left to MA's own
# stop and end-of-stream handling.
ECHO_PLAYBACK_STATES = {
    "PLAYING": PlaybackState.PLAYING,
    "BUFFER_UNDERRUN": PlaybackState.PLAYING,
    "STOPPED": PlaybackState.PAUSED,
    "PAUSED": PlaybackState.PAUSED,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return AlexaProvider(mass, manifest, config, SUPPORTED_FEATURES)


async def save_cookie(login: AlexaLogin, username: str, mass: MusicAssistant) -> None:
    """Save the cookie file for the Alexa login."""
    if login._session is None:
        _LOGGER.error("AlexaLogin session is not initialized.")
        return

    cookie_dir = os.path.join(mass.storage_path, ".alexa")
    await asyncio.to_thread(os.makedirs, cookie_dir, exist_ok=True)
    cookie_path = os.path.join(cookie_dir, f"alexa_media.{username}.pickle")
    login._cookiefile = [login._outputpath(cookie_path)]
    if (login._cookiefile[0]) and await asyncio.to_thread(os.path.exists, login._cookiefile[0]):
        _LOGGER.debug("Removing outdated cookiefile %s", login._cookiefile[0])
        await delete_cookie(login._cookiefile[0])
    cookie_jar = login._session.cookie_jar
    assert isinstance(cookie_jar, aiohttp.CookieJar)
    if login._debug:
        _LOGGER.debug("Saving cookie to %s", login._cookiefile[0])
    try:
        await asyncio.to_thread(cookie_jar.save, login._cookiefile[0])
    except OSError, EOFError, TypeError, AttributeError:
        _LOGGER.debug("Error saving pickled cookie to %s", login._cookiefile[0])


async def delete_cookie(cookiefile: str) -> None:
    """Delete the specified cookie file."""
    if await asyncio.to_thread(os.path.exists, cookiefile):
        try:
            await asyncio.to_thread(os.remove, cookiefile)
            _LOGGER.debug("Deleted cookie file: %s", cookiefile)
        except OSError as e:
            _LOGGER.error("Failed to delete cookie file %s: %s", cookiefile, e)
    else:
        _LOGGER.debug("Cookie file %s does not exist, nothing to delete.", cookiefile)


async def load_cookie(login: AlexaLogin) -> dict[str, str] | None:
    """
    Restore a previously saved Alexa session into the login's aiohttp session.

    :param login: The AlexaLogin whose session cookie jar should be populated.
    """
    cookiefile = login._cookiefile[0] if login._cookiefile else None
    if not cookiefile or not await asyncio.to_thread(os.path.exists, cookiefile):
        return None
    if login._session is None:
        login._create_session()
    # aiohttp 3.14 saves the cookie jar as JSON, which alexapy's own load_cookie()
    # cannot parse. Load it with aiohttp's loader into the session jar (preserving
    # the cookie domains required for auth) and return the cookies for login().
    cookie_jar = login._session.cookie_jar
    assert isinstance(cookie_jar, aiohttp.CookieJar)
    try:
        await asyncio.to_thread(cookie_jar.load, cookiefile)
    except (OSError, EOFError, TypeError, ValueError, AttributeError) as ex:
        _LOGGER.debug("Error loading cookie from %s: %s", cookiefile, ex)
        return None
    cookies = login._get_cookies_from_session()
    return cast("dict[str, str]", cookies) if cookies else None


async def _request_with_session(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    json_data: dict[str, Any] | None,
    timeout: int,
    auth: BasicAuth | None,
) -> str:
    """
    Handle an API request with a provided aiohttp session.

    :param session: The aiohttp session to use.
    :param method: HTTP method to use for the request.
    :param url: Full URL for the request.
    :param json_data: Optional JSON payload or query params.
    :param timeout: Timeout in seconds for the request.
    :param auth: Optional basic auth credentials.
    """
    request_timeout = aiohttp.ClientTimeout(total=timeout)
    if method.upper() == "GET":
        async with session.get(url, params=json_data, timeout=request_timeout, auth=auth) as resp:
            resp_text = await resp.text()
            if resp.status < 200 or resp.status >= 300:
                msg = (
                    f"Failed API request to {url}: Status code: {resp.status}, "
                    f"Response: {resp_text}"
                )
                _LOGGER.error(msg)
                raise ActionUnavailable(msg)
            return resp_text

    async with session.request(
        method.upper(),
        url,
        json=json_data,
        timeout=request_timeout,
        auth=auth,
    ) as resp:
        resp_text = await resp.text()
        if resp.status < 200 or resp.status >= 300:
            msg = f"Failed API request to {url}: Status code: {resp.status}, Response: {resp_text}"
            _LOGGER.error(msg)
            raise ActionUnavailable(msg)
        return resp_text


async def api_request(
    provider: PlayerProvider,
    endpoint: str,
    method: str = "POST",
    json_data: dict[str, Any] | None = None,
    timeout: int = 10,
) -> str:
    """
    Send a request to the configured Music Assistant / Alexa API.

    Returns the response text on success or raises `ActionUnavailable` on failure.
    """
    url, auth = _api_target(provider, endpoint)
    session = provider.mass.http_session
    try:
        return await _request_with_session(session, method, url, json_data, timeout, auth)
    except (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError) as err:
        if isinstance(err, aiohttp.ClientConnectorError):
            raise
        # the skill server may close a pooled keep-alive connection while it is idle,
        # and aiohttp does not retry a POST on a fresh one by itself
        _LOGGER.debug("Retrying request to %s on a fresh connection: %s", url, err)
        return await _request_with_session(session, method, url, json_data, timeout, auth)


def _api_target(provider: PlayerProvider, endpoint: str) -> tuple[str, BasicAuth | None]:
    """Return the full URL and basic auth for an endpoint of the configured API."""
    username = provider.get_setup_value(CONF_API_BASIC_AUTH_USERNAME)
    password = provider.get_setup_value(CONF_API_BASIC_AUTH_PASSWORD)

    auth = None
    if username is not None and password is not None:
        auth = BasicAuth(str(username), str(password))

    api_url = str(provider.get_setup_value(CONF_API_URL) or "")
    return f"{api_url.rstrip('/')}/{endpoint.lstrip('/')}", auth


async def get_playback_state(provider: AlexaProvider, player_id: str) -> dict[str, Any] | None:
    """
    Return what the Echo last reported to the skill API for this player.

    Returns None when the API cannot be reached, answers with an error or lacks the
    endpoint (older skill versions); unlike api_request this is quiet, as it runs on
    every poll.
    """
    if provider.mass.loop.time() < provider._playback_state_retry_at:
        return None
    url, auth = _api_target(provider, "/alexa/playback-state")
    try:
        async with provider.mass.http_session.get(
            url,
            params={"player_id": player_id},
            auth=auth,
            timeout=aiohttp.ClientTimeout(total=5),
        ) as resp:
            # an error answer (e.g. a slow 504) backs off like an unreachable API
            resp.raise_for_status()
            data = await resp.json(content_type=None)
    except aiohttp.ClientError, TimeoutError:
        provider._playback_state_retry_at = provider.mass.loop.time() + PLAYBACK_STATE_RETRY_DELAY
        return None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _parse_json_object(text: str) -> dict[str, Any]:
    """Return text parsed as a JSON object, or an empty dict if it isn't one."""
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class AlexaDevice:
    """Representation of an Alexa Device."""

    _device_type: str
    device_serial_number: str
    _device_family: str
    _cluster_members: str
    _locale: str


class AlexaPlayer(PlayerProtocol):
    """Implementation of an Alexa Player."""

    def __init__(
        self,
        provider: AlexaProvider,
        protocol_id: str,
        device: AlexaDevice,
    ) -> None:
        """Initialize AlexaPlayer."""
        super().__init__(provider, protocol_id)
        self.device = device
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.VOLUME_SET,
            PlayerFeature.PAUSE,
        }
        self._attr_name = protocol_id
        self._attr_device_info = DeviceInfo()
        self._attr_device_info.add_identifier(
            IdentifierType.SERIAL_NUMBER, device.device_serial_number
        )
        self._attr_powered = False
        self._attr_available = True
        self._attr_needs_poll = True
        self._echo_volume: int | None = None
        self._volume_set_at = -math.inf
        self._volume_sending = False
        self._volume_retried = False
        self._volume_task: asyncio.Task[None] | None = None
        self._volume_read_at = -math.inf
        # The skill API report already applied, so a repeat doesn't undo later changes.
        self._position_observed_at: float | None = None
        # Bumped by every playback command, so a report fetched before it is discarded.
        self._playback_generation = 0
        # When MA's last playback command completed; an Echo report observed before it
        # describes the state that command replaced.
        self._command_completed_at = -math.inf
        # Keep track of the last metadata we pushed to avoid unnecessary uploads
        self._last_meta_checksum: str | None = None
        # Keep last stream url pushed (set in play_media)
        self._last_stream_url: str | None = None
        # Set once the skill shows it keeps its player screen open across commands.
        self._skill_keeps_screen_open = False
        # Requests to the skill go out one at a time, so it gets them in the order of the commands.
        self._skill_request_lock = asyncio.Lock()

    @property
    def api(self) -> AlexaAPI:
        """Get the AlexaAPI instance for this player."""
        provider = cast("AlexaProvider", self.provider)
        return AlexaAPI(self.device, provider.login)

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the playback methods, without track by track: it reports no end of a track."""
        return super().playback_methods - {PlaybackMethod.TRACK_BY_TRACK}

    async def stop(self) -> None:
        """Handle STOP command on the player."""
        self._playback_generation += 1
        provider = cast("AlexaProvider", self.provider)

        utter = await provider.get_intent_utterance("AMAZON.StopIntent", "stop")
        await self.api.run_custom(utter)

        # Reports requested while the command was out describe the state before it.
        self._playback_generation += 1
        self._command_completed_at = time.time()
        self._attr_paused_position_reliable = False
        self._attr_current_media = None
        self._attr_playback_state = PlaybackState.IDLE
        self.update_state()

    async def play(self) -> None:
        """Handle PLAY command on the player."""
        self._playback_generation += 1
        provider = cast("AlexaProvider", self.provider)

        if not await self._send_to_open_screen("resume"):
            utter = await provider.get_intent_utterance("AMAZON.ResumeIntent", "resume")
            await self.api.run_custom(utter)

        # Reports requested while the command was out describe the state before it.
        self._playback_generation += 1
        self._command_completed_at = time.time()
        self._attr_paused_position_reliable = False
        self._hold_position()
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def pause(self) -> None:
        """Handle PAUSE command on the player."""
        self._playback_generation += 1
        provider = cast("AlexaProvider", self.provider)

        if not await self._send_to_open_screen("pause"):
            utter = await provider.get_intent_utterance("AMAZON.PauseIntent", "pause")
            await self.api.run_custom(utter)

        # Reports requested while the command was out describe the state before it.
        self._playback_generation += 1
        self._command_completed_at = time.time()
        self._attr_paused_position_reliable = False
        self._hold_position()
        self._attr_playback_state = PlaybackState.PAUSED
        self.update_state()

    async def volume_set(self, volume_level: int) -> None:
        """Handle VOLUME_SET command on the player."""
        self._attr_volume_level = volume_level
        self._schedule_volume_send()

    @property
    def poll_interval(self) -> int:
        """Poll often while playing or paused, when the Echo can move on its own."""
        if self.playback_state == PlaybackState.PLAYING:
            return VOLUME_POLL_INTERVAL_PLAYING
        if self.playback_state == PlaybackState.PAUSED:
            return POSITION_POLL_INTERVAL
        return VOLUME_POLL_INTERVAL_IDLE

    async def poll(self) -> None:
        """Correct the position from the skill API, and read the volume back from Amazon."""
        await self._correct_position()
        if (
            self.playback_state == PlaybackState.PAUSED
            and self.mass.loop.time() - self._volume_read_at < VOLUME_POLL_INTERVAL_IDLE
        ):
            # Polled often only for the position; read the volume at the idle pace.
            return
        await self._read_volume()

    async def on_detach(self) -> None:
        """Drop a volume change still waiting or being sent."""
        self.mass.cancel_timer(f"alexa_volume_{self.protocol_id}")
        if self._volume_task is not None:
            self._volume_task.cancel()
        await super().on_detach()

    async def play_media(self, media: PlayerMedia) -> None:
        """Handle PLAY MEDIA on the player."""
        self._playback_generation += 1
        stream_url = await self.provider.mass.streams.resolve_stream_url(self.protocol_id, media)

        payload = {
            "streamUrl": stream_url,
            "title": media.title,
            "artist": media.artist,
            "album": media.album,
            "imageUrl": media.image_url,
            **self._track_timing(media),
        }

        async with self._skill_request_lock:
            answer = _parse_json_object(
                await api_request(
                    self.provider,
                    "/ma/push-url",
                    method="POST",
                    json_data={**payload, "playerId": self._skill_player_id, "canSkipSpeech": True},
                    timeout=10,
                )
            )
        # Only a skill that keeps its screen open answers with pageLive (true or false).
        if "pageLive" in answer:
            self._skill_keeps_screen_open = True
        screen_handled = bool(answer.get("pageLive"))

        # Save last pushed stream url so metadata updates can reuse it
        self._last_stream_url = stream_url

        alexa_locale = self.provider.config.get_value(CONF_ALEXA_LANGUAGE)

        ask_command_key = f"play_audio_{alexa_locale or 'default'}"

        if ask_command_key not in ALEXA_LANGUAGE_COMMANDS:
            _LOGGER.debug(
                "Ask command key %s not found in ALEXA_LANGUAGE_COMMANDS.",
                ask_command_key,
            )
            ask_command_key = "play_audio_default"

        _LOGGER.debug(
            "Using ask command key: %s -> %s",
            ask_command_key,
            ALEXA_LANGUAGE_COMMANDS[ask_command_key],
        )

        if not screen_handled:
            await self.api.run_custom(ALEXA_LANGUAGE_COMMANDS[ask_command_key])
        # Reports requested while the command was out describe the state before it.
        self._playback_generation += 1
        self._command_completed_at = time.time()
        self._attr_paused_position_reliable = False
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        self._attr_playback_state = PlaybackState.PLAYING
        self._attr_current_media = media
        self.update_state()

    def on_player_media_updated(self) -> None:
        """
        Handle callback when the current media of the player is updated.

        Upload the stream URL and media metadata (title/artist/album/imageUrl)
        to the configured Music Assistant / Alexa API so the Alexa side can
        display/update the playing item.
        """
        if self._last_stream_url is None or self.player is None:
            return

        media = self.player.current_media

        async def _upload_metadata() -> None:
            stream_url = self._last_stream_url
            if media is not None:
                title = media.title
                artist = media.artist
                album = media.album
                image_url = media.image_url
            else:
                return

            meta_checksum = (
                f"{stream_url}-{album}-{artist}-{title}-{image_url}-{media.queue_item_id}"
            )
            if meta_checksum == self._last_meta_checksum:
                return

            payload = {
                "streamUrl": stream_url,
                "title": title,
                "artist": artist,
                "album": album,
                "imageUrl": image_url,
                # Lets a skill driving several Echos update the right one.
                "playerId": self._skill_player_id,
                **self._track_timing(media),
            }

            await api_request(
                self.provider, "/ma/push-url", method="POST", json_data=payload, timeout=10
            )

            # store last pushed values
            self._last_meta_checksum = meta_checksum

        self.mass.create_task(
            _upload_metadata(), task_name=f"alexa_upload_metadata_{self.protocol_id}"
        )

    def _schedule_volume_send(self, delay: float = VOLUME_SEND_DELAY, retry: bool = False) -> None:
        """Show the change, and send it once a slider's burst of values stops."""
        self._volume_set_at = self.mass.loop.time()
        self._volume_retried = retry
        self.update_state()

        def _start_send() -> None:
            if self._volume_task is None or self._volume_task.done():
                self._volume_task = self.mass.create_task(self._send_volume())

        self.mass.call_later(delay, _start_send, task_id=f"alexa_volume_{self.protocol_id}")

    async def _send_volume(self) -> None:
        """Step the Echo to MA's volume, again if that changed while a step was sent."""
        if self._volume_sending:
            return
        provider = cast("AlexaProvider", self.provider)
        self._volume_sending = True
        sent = None
        corrected = False
        try:
            volumes = await provider.get_volumes()
            self._echo_volume = volumes.get(self.device.device_serial_number)
            while (target := self._attr_volume_level) is not None and target != sent:
                sent = target
                if self._echo_volume is None:
                    await self.api.set_volume(target / 100)
                elif target == 0 or target != self._echo_volume:
                    amount = -100 if target == 0 else target - self._echo_volume
                    self._echo_volume = await provider.step_volume(self.device, amount)
                    self.logger.debug(
                        "%s volume: step %+d to %s, now %s",
                        self.display_name,
                        amount,
                        target,
                        self._echo_volume,
                    )
                    if abs(self._echo_volume - target) > 1 and not corrected:
                        sent, corrected = None, True
        except (AlexapyError, aiohttp.ClientError, TimeoutError, ValueError) as err:
            self.logger.warning("Could not set the volume of %s: %s", self.display_name, err)
            self._echo_volume = None
            failed = True
        else:
            failed = False
        finally:
            self._volume_sending = False
        if failed:
            if not self._volume_retried:
                self._schedule_volume_send(VOLUME_READ_MAX_AGE, retry=True)
            return
        if self._echo_volume is not None:
            self._attr_volume_level = self._echo_volume
        self._volume_set_at = self.mass.loop.time()
        self.update_state()

    async def _send_to_open_screen(self, command: str) -> bool:
        """Send pause/resume to the skill's open screen; return True if the screen handled it."""
        # Waits for a new track still being sent, so the skill gets the track first.
        async with self._skill_request_lock:
            # An older skill has no /ma/control: only try once it has shown it keeps its screen open.
            if not self._skill_keeps_screen_open:
                return False
            try:
                resp = await api_request(
                    self.provider,
                    "/ma/control",
                    method="POST",
                    json_data={
                        "playerId": self._skill_player_id,
                        "command": command,
                        "canSkipSpeech": True,
                    },
                    timeout=5,
                )
            except ActionUnavailable, aiohttp.ClientError, TimeoutError:
                # Don't try again until the skill confirms with its next pageLive answer.
                self._skill_keeps_screen_open = False
                return False
        # pageLive: true means the skill has taken the command over. The skill must apply these
        # in the order it got them, e.g. a pause right after a new track pauses the new track.
        return bool(_parse_json_object(resp).get("pageLive"))

    async def _correct_position(self) -> None:
        """
        Correct elapsed time and play/pause state from the Echo's own reports.

        In flow mode the elapsed time is the position in the whole flow stream, which is
        exactly the stream offset the Echo reports; MA maps it to the right queue item.
        """
        if self.playback_state == PlaybackState.IDLE:
            # Stopped by MA; the Echo has nothing newer to say about this queue.
            return
        generation = self._playback_generation
        requested_at = time.time()
        report = await get_playback_state(
            cast("AlexaProvider", self.provider), self._skill_player_id
        )
        if generation != self._playback_generation:
            # A playback command ran while the report was on its way; it describes the past.
            return
        if not report or not report.get("current"):
            # No report (yet), or the Echo is still on an older stream.
            return
        state = ECHO_PLAYBACK_STATES.get(str(report.get("activity")))
        offset_ms = report.get("offsetMs")
        age = report.get("ageSeconds")
        observed_at = report.get("observedAt")
        if (
            state is None
            or not isinstance(offset_ms, (int, float))
            or not isinstance(age, (int, float))
            or observed_at == self._position_observed_at
        ):
            return
        # The age keeps the observation on MA's clock even if the skill API runs elsewhere.
        # The answer was built after the request went out, so this is the latest it can be.
        if requested_at - age < self._command_completed_at:
            # Cached from before MA's last playback command, so older than what MA knows.
            return
        self._position_observed_at = observed_at
        self._attr_elapsed_time = offset_ms / 1000
        self._attr_elapsed_time_last_updated = time.time() - age
        self._attr_playback_state = state
        # The Echo's paused offset is its real position, so the queue may follow it.
        self._attr_paused_position_reliable = state == PlaybackState.PAUSED
        self.update_state()

    def _hold_position(self) -> None:
        """
        Keep the position reached so far as the anchor from now on.

        A pause freezes the clock estimate where it is, and a resume continues from the
        paused position (also one the Echo reported) instead of adding the paused time.
        """
        now = time.time()
        if (
            self._attr_playback_state == PlaybackState.PLAYING
            and self._attr_elapsed_time is not None
            and self._attr_elapsed_time_last_updated is not None
        ):
            self._attr_elapsed_time += now - self._attr_elapsed_time_last_updated
        self._attr_elapsed_time_last_updated = now

    async def _read_volume(self) -> None:
        """Read the Echo's volume back from Amazon."""
        set_at = self._volume_set_at
        if self._volume_sending or self.mass.loop.time() - set_at < VOLUME_POLL_HOLD:
            return
        provider = cast("AlexaProvider", self.provider)
        if provider._volumes_lock.locked():
            return
        self._volume_read_at = self.mass.loop.time()
        try:
            volumes = await provider.get_volumes()
        except (AlexapyError, aiohttp.ClientError, TimeoutError, ValueError) as err:
            self.logger.debug("Could not read the volume of %s: %s", self.display_name, err)
            return
        if self._volume_sending or self._volume_set_at != set_at:
            return
        if (volume := volumes.get(self.device.device_serial_number)) is None:
            return
        self._echo_volume = volume
        if volume == self._attr_volume_level:
            return
        self.logger.debug("%s volume: changed on the Echo to %s", self.display_name, volume)
        self._attr_volume_level = volume
        self.update_state()

    def _track_timing(self, media: PlayerMedia) -> dict[str, Any]:
        """
        Return the queue item, duration and elapsed time of the media, for the skill to show.

        :param media: The media the skill is told about.
        """
        # In flow mode the Echo plays one endless stream: the skill can't read a track's
        # duration or position from it, so MA tells it.
        timing: dict[str, Any] = {}
        if media.queue_item_id:
            timing["queueItemId"] = media.queue_item_id
        if media.duration:
            timing["durationMs"] = int(media.duration * 1000)
        # The media's own position: for a radio song with a duration it is the position in
        # that song, not how long the station has played (which the queue's elapsed time is).
        if media.elapsed_time is not None:
            elapsed: float = media.elapsed_time
            if (
                self.playback_state == PlaybackState.PLAYING
                and (corrected := media.corrected_elapsed_time) is not None
            ):
                elapsed = corrected
            timing["elapsedMs"] = int(elapsed * 1000)
        return timing

    @property
    def _skill_player_id(self) -> str:
        """Return the id the skill knows this Echo by: its Music Assistant player id."""
        return self.player.player_id if self.player else self.protocol_id


class AlexaProvider(PlayerProvider):
    """Implementation of an Alexa Device Provider."""

    login: AlexaLogin
    devices: dict[str, AlexaDevice]

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """
        Return the config entries for the Alexa provider.

        Amazon credentials, the companion API details and the login are collected by the
        interactive setup flow (see ``setup_flow.py``); only the language option is
        configurable here.
        """
        return (
            ConfigEntry(
                key=CONF_ALEXA_LANGUAGE,
                type=ConfigEntryType.STRING,
                required=True,
                options=[
                    ConfigValueOption("en-US"),
                    ConfigValueOption("en-CA"),
                    ConfigValueOption("de-DE"),
                    ConfigValueOption("es-ES"),
                    ConfigValueOption("fr-FR"),
                    ConfigValueOption("fr-CA"),
                    ConfigValueOption("it-IT"),
                    ConfigValueOption("pt-BR"),
                    ConfigValueOption("nl-NL"),
                ],
                default_value="en-US",  # choose a sensible default
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self.devices = {}
        self._volumes: dict[str, int] | None = None
        self._volumes_read_at = -math.inf
        self._volumes_lock = asyncio.Lock()
        self._playback_state_retry_at = -math.inf
        self._intents: list[dict[str, Any]] | None = None
        self._invocation_name: str | None = None

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""
        self.login = AlexaLogin(
            url=str(self.get_setup_value(CONF_URL)),
            email=str(self.get_setup_value(CONF_USERNAME)),
            password=str(self.get_setup_value(CONF_PASSWORD)),
            outputpath=lambda x: x,
        )

        cookie_dir = os.path.join(self.mass.storage_path, ".alexa")
        await asyncio.to_thread(os.makedirs, cookie_dir, exist_ok=True)
        cookie_path = os.path.join(
            cookie_dir, f"alexa_media.{self.get_setup_value(CONF_USERNAME)}.pickle"
        )
        self.login._cookiefile = [self.login._outputpath(cookie_path)]

        await self.login.login(cookies=await load_cookie(self.login))

        devices = await AlexaAPI.get_devices(self.login)

        if devices is None:
            return

        alexa_locale = str(self.config.get_value(CONF_ALEXA_LANGUAGE, "en-US"))

        for device in devices:
            if device.get("capabilities") and "MUSIC_SKILL" in device.get("capabilities"):
                protocol_id = device["accountName"]
                # Initialize AlexaDevice
                device_object = AlexaDevice()
                device_object._device_type = device["deviceType"]
                device_object.device_serial_number = device["serialNumber"]
                device_object._device_family = device["deviceOwnerCustomerId"]
                device_object._cluster_members = device["clusterMembers"]
                device_object._locale = alexa_locale
                self.devices[protocol_id] = device_object

        if self.devices:
            # builds the csrf header the volume calls need
            AlexaAPI(next(iter(self.devices.values())), self.login)
        await self._load_intents()

    async def discover_players(self) -> None:
        """Register the Echo devices of the account that have no attached protocol."""
        for protocol_id, device in self.devices.items():
            if self.get_protocol(protocol_id) or not self.mass.players.wants_protocol(protocol_id):
                continue
            await self.mass.players.register(AlexaPlayer(self, protocol_id, device))

    async def get_volumes(self) -> dict[str, int]:
        """Return each Echo's volume by serial number, read once per poll round."""
        async with self._volumes_lock:
            if self.mass.loop.time() - self._volumes_read_at < VOLUME_READ_MAX_AGE:
                if self._volumes is None:
                    raise AlexapyError("volume read failed moments ago")
                return self._volumes
            self._volumes = None
            try:
                async with asyncio.timeout(VOLUME_READ_TIMEOUT):
                    # Amazon updates this a few seconds after a change made on the Echo
                    response = await AlexaAPI._static_request(
                        "get", self.login, "/api/devices/deviceType/dsn/audio/v1/allDeviceVolumes"
                    )
                    if not response:
                        raise AlexapyError("no volume readback")
                    body = await response.json(content_type=None)
                self._volumes = volumes = {
                    item["dsn"]: item["speakerVolume"]
                    for item in body.get("volumes", [])
                    if item.get("dsn") and item.get("speakerVolume") is not None
                }
            finally:
                self._volumes_read_at = self.mass.loop.time()
            return volumes

    async def step_volume(self, device: AlexaDevice, amount: int) -> int:
        """Change an Echo's volume by a step and return its new volume."""
        uri = (
            f"/api/devices/{device._device_type}/{device.device_serial_number}"
            "/audio/v2/speakerVolume"
        )
        data = {
            "dsn": device.device_serial_number,
            "deviceType": device._device_type,
            "amount": amount,
            "muted": False,
            "synchronous": True,
        }
        async with self._volumes_lock:
            async with asyncio.timeout(VOLUME_STEP_TIMEOUT):
                response = await AlexaAPI._static_request("put", self.login, uri, data=data)
                body = await response.json(content_type=None) if response else {}
            if (volume := body.get("speakerVolume")) is None:
                raise AlexapyError(f"volume step failed: {body.get('error')}")
            if self._volumes and device.device_serial_number in self._volumes:
                self._volumes[device.device_serial_number] = int(volume)
        return int(volume)

    async def get_intent_utterance(self, intent_name: str, default: str) -> str:
        """
        Return the first utterance for the given intent name (cached).

        If intents are not yet cached, attempt to load them.
        """
        if self._intents is None:
            await self._load_intents()

        for intent in self._intents or []:
            if intent.get("intent") == intent_name:
                utts = cast("list[str]", intent.get("utterances") or [])
                if utts:
                    utter = utts[0]
                    if self._invocation_name:
                        inv = self._invocation_name.strip()
                        return f"{inv} {utter}".strip()
                    return utter
        return default

    @lock
    async def _load_intents(self) -> None:
        """Load intents from the configured API and cache them on the provider."""
        resp = await api_request(self, "/alexa/intents", method="GET", timeout=5)
        data = json.loads(resp)
        if isinstance(data, dict):
            # cache invocationName if present
            self._invocation_name = data.get("invocationName")
            self._intents = data.get("intents", []) or []
        else:
            self._intents = []
