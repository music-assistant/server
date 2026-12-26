"""Test the login support of the Podcast RSS Feed provider."""

import ssl
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from music_assistant_models.enums import MediaType, ProviderType
from music_assistant_models.errors import LoginFailed, ProviderUnavailableError
from music_assistant_models.provider import ProviderManifest

from music_assistant.constants import CONF_PASSWORD, CONF_PROVIDERS, CONF_USERNAME
from music_assistant.helpers.podcast_parsers import get_podcastparser_dict
from music_assistant.mass import MusicAssistant
from music_assistant.providers.podcastfeed import (
    CONF_FEED_URL,
    SUPPORTED_FEATURES,
    PodcastMusicprovider,
    setup_flow,
)
from music_assistant.providers.podcastfeed.helpers import resolve_login_protected_stream_url
from music_assistant.providers.podcastfeed.setup_flow import (
    _apply_submitted_values,
    _validate_setup_data,
)

if TYPE_CHECKING:
    from music_assistant_models.setup_flow import SetupFlowStep

LOGIN = encode_basic_auth("listener@example.com", "secret")
WRONG_LOGIN = encode_basic_auth("listener@example.com", "wrong")
FEED = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Members Show</title>
<item><title>Episode 1</title><guid>ep1</guid>
<enclosure url="https://example.com/ep1.mp3" type="audio/mpeg"/></item>
</channel></rss>"""


@pytest.fixture(scope="module")
def https(tmp_path_factory: pytest.TempPathFactory) -> ssl.SSLContext:
    """Return a server context with a self-signed certificate, for hosts reached over https."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    pem_file = tmp_path_factory.mktemp("https") / "server.pem"
    pem_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem_file)
    return context


def _client_session() -> aiohttp.ClientSession:
    """Return a session that accepts the self-signed certificate of the test hosts."""
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False))


class _HostChain:
    """Local stand-ins for a tracker, a login protected host and a CDN, recording each request."""

    def __init__(self, *, login_host_serves_audio: bool = False) -> None:
        """Initialize the chain."""
        self.login_host_serves_audio = login_host_serves_audio
        self.authorization_by_host: dict[str, list[str | None]] = {
            "tracker": [],
            "login_host": [],
            "cdn": [],
        }
        self.tracker_url = ""
        self.login_host_url = ""
        self.cdn_url = ""

    def app(self, host: str, handler: Callable[[web.Request], web.Response]) -> web.Application:
        """Return an app for one host that records the Authorization header it receives."""

        async def record_and_handle(request: web.Request) -> web.Response:
            self.authorization_by_host[host].append(request.headers.get("Authorization"))
            return handler(request)

        app = web.Application()
        app.router.add_route("GET", "/{tail:.*}", record_and_handle)
        return app

    def tracker(self, _request: web.Request) -> web.Response:
        """Redirect to the login protected host, like a download tracker does."""
        raise web.HTTPFound(f"{self.login_host_url}/streamlink/ep1.mp3")

    def login_host(self, request: web.Request) -> web.Response:
        """Ask for the login, then hand out a tokenized CDN link or the audio itself."""
        if request.headers.get("Authorization") != LOGIN:
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="Members"'})
        if self.login_host_serves_audio:
            return web.Response(body=b"audio", content_type="audio/mpeg")
        raise web.HTTPFound(f"{self.cdn_url}/ep1.mp3?token=abc")

    def cdn(self, _request: web.Request) -> web.Response:
        """Serve the audio."""
        return web.Response(body=b"audio", content_type="audio/mpeg")


@asynccontextmanager
async def _serve_chain(
    chain: _HostChain, login_host_ssl: ssl.SSLContext | None
) -> AsyncIterator[aiohttp.ClientSession]:
    """
    Serve each host of the chain on its own port, so each is a separate origin.

    :param chain: The hosts to serve.
    :param login_host_ssl: Context to serve the login protected host over https, None for http.
    """
    servers = [
        TestServer(chain.app("tracker", chain.tracker)),
        TestServer(chain.app("login_host", chain.login_host)),
        TestServer(chain.app("cdn", chain.cdn)),
    ]
    for server, ssl_context in zip(servers, (None, login_host_ssl, None), strict=True):
        await server.start_server(ssl=ssl_context)
    chain.tracker_url, chain.login_host_url, chain.cdn_url = (
        str(server.make_url("")).rstrip("/") for server in servers
    )
    try:
        async with _client_session() as session:
            yield session
    finally:
        for server in servers:
            await server.close()


def _provider(
    session: aiohttp.ClientSession, enclosure_url: str, feed_authorization: str | None = LOGIN
) -> PodcastMusicprovider:
    """Return a provider serving one episode, bypassing the feed fetch."""
    mass = Mock()
    mass.http_session = session
    manifest = Mock(domain="podcastfeed")
    config = Mock(instance_id="podcastfeed--test", enabled=True)
    config.get_value.side_effect = lambda key, default=None: (
        "INFO" if key == "log_level" else default
    )
    provider = PodcastMusicprovider(mass, manifest, config, SUPPORTED_FEATURES)
    provider.feed_url = "https://example.com/feed.xml"
    provider.podcast_id = "testpodcast"
    provider.feed_authorization = feed_authorization
    provider.parsed_podcast = {
        "title": "Members Show",
        "episodes": [{"guid": "ep1", "enclosures": [{"url": enclosure_url}]}],
    }
    return provider


async def test_login_only_reaches_the_host_that_asks_for_it(https: ssl.SSLContext) -> None:
    """The tracker and the CDN never see the login, and the stream starts at the CDN link."""
    chain = _HostChain()
    async with _serve_chain(chain, https) as session:
        provider = _provider(session, f"{chain.tracker_url}/redirect.mp3")
        details = await provider.get_stream_details("ep1", MediaType.PODCAST_EPISODE)

    assert details.path == f"{chain.cdn_url}/ep1.mp3?token=abc"
    assert details.extra_input_args == []
    assert chain.authorization_by_host == {
        "tracker": [None],
        "login_host": [None, LOGIN],
        "cdn": [],
    }


async def test_login_goes_with_a_stream_served_by_the_host_that_asks_for_it(
    https: ssl.SSLContext,
) -> None:
    """A host that serves the audio after the login gets the login from ffmpeg as well."""
    chain = _HostChain(login_host_serves_audio=True)
    async with _serve_chain(chain, https) as session:
        provider = _provider(session, f"{chain.tracker_url}/redirect.mp3")
        details = await provider.get_stream_details("ep1", MediaType.PODCAST_EPISODE)

    assert details.path == f"{chain.login_host_url}/streamlink/ep1.mp3"
    assert details.extra_input_args == ["-headers", f"Authorization: {LOGIN}\r\n"]
    assert chain.authorization_by_host["tracker"] == [None]


async def test_rejected_login_raises_login_failed(https: ssl.SSLContext) -> None:
    """A wrong password is reported as a failed login."""
    chain = _HostChain()
    async with _serve_chain(chain, https) as session:
        with pytest.raises(LoginFailed):
            await resolve_login_protected_stream_url(
                session=session,
                url=f"{chain.tracker_url}/redirect.mp3",
                feed_url="https://example.com/feed.xml",
                authorization=WRONG_LOGIN,
            )


async def test_login_is_not_sent_to_another_host_over_http() -> None:
    """A host other than the feed's own that asks for the login over http does not get it."""
    chain = _HostChain()
    async with _serve_chain(chain, None) as session:
        provider = _provider(session, f"{chain.tracker_url}/redirect.mp3")
        with pytest.raises(LoginFailed) as err:
            await provider.get_stream_details("ep1", MediaType.PODCAST_EPISODE)

    assert err.value.translation_key == "login_needs_https"
    assert chain.authorization_by_host == {"tracker": [None], "login_host": [None], "cdn": []}


async def test_signed_episode_link_reaches_the_host_unchanged() -> None:
    """A percent-encoded signature in the episode link is sent exactly as the feed gives it."""
    signed_query = "sig=a%2Fb%3D"

    async def login_host(request: web.Request) -> web.Response:
        if request.raw_path.partition("?")[2] != signed_query:
            return web.Response(status=403)
        if request.headers.get("Authorization") != LOGIN:
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="Members"'})
        return web.Response(body=b"audio", content_type="audio/mpeg")

    app = web.Application()
    app.router.add_get("/ep1.mp3", login_host)
    server = TestServer(app)
    await server.start_server()
    host_url = str(server.make_url("")).rstrip("/")
    episode_url = f"{host_url}/ep1.mp3?{signed_query}"
    try:
        async with aiohttp.ClientSession() as session:
            stream_url, login_needed = await resolve_login_protected_stream_url(
                session=session,
                url=episode_url,
                feed_url=f"{host_url}/feed.xml",
                authorization=LOGIN,
            )
    finally:
        await server.close()

    assert stream_url == episode_url
    assert login_needed


async def test_login_follows_a_redirect_that_stays_on_the_login_host() -> None:
    """A redirect on the host that checked the login keeps the login for the next address."""
    authorization_by_path: dict[str, list[str | None]] = {"/streamlink": [], "/files/ep1.mp3": []}

    async def login_host(request: web.Request) -> web.Response:
        authorization_by_path[request.path].append(request.headers.get("Authorization"))
        if request.headers.get("Authorization") != LOGIN:
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="Members"'})
        if request.path == "/streamlink":
            raise web.HTTPFound("/files/ep1.mp3")
        return web.Response(body=b"audio", content_type="audio/mpeg")

    app = web.Application()
    app.router.add_get("/{tail:.*}", login_host)
    server = TestServer(app)
    await server.start_server()
    host_url = str(server.make_url("")).rstrip("/")
    try:
        async with aiohttp.ClientSession() as session:
            stream_url, login_needed = await resolve_login_protected_stream_url(
                session=session,
                url=f"{host_url}/streamlink",
                feed_url=f"{host_url}/feed.xml",
                authorization=LOGIN,
            )
    finally:
        await server.close()

    assert stream_url == f"{host_url}/files/ep1.mp3"
    assert login_needed
    assert authorization_by_path == {"/streamlink": [None, LOGIN], "/files/ep1.mp3": [LOGIN]}


async def test_episode_without_login_keeps_its_enclosure_url(https: ssl.SSLContext) -> None:
    """Without a login the enclosure url is streamed as is, without resolving it first."""
    chain = _HostChain()
    async with _serve_chain(chain, https) as session:
        provider = _provider(session, f"{chain.tracker_url}/redirect.mp3")
        provider.feed_authorization = None
        details = await provider.get_stream_details("ep1", MediaType.PODCAST_EPISODE)

    assert details.path == f"{chain.tracker_url}/redirect.mp3"
    assert details.extra_input_args == []
    assert chain.authorization_by_host["tracker"] == []


@asynccontextmanager
async def _serve_feed(query: str = "") -> AsyncIterator[tuple[aiohttp.ClientSession, str]]:
    """
    Serve a feed that needs the login.

    :param query: Query the feed url carries, which the feed only accepts unchanged.
    """

    async def feed(request: web.Request) -> web.Response:
        if request.raw_path.partition("?")[2] != query:
            return web.Response(status=403)
        if request.headers.get("Authorization") != LOGIN:
            return web.Response(status=401, headers={"WWW-Authenticate": "Basic"})
        return web.Response(body=FEED, content_type="application/rss+xml")

    app = web.Application()
    app.router.add_get("/feed.xml", feed)
    server = TestServer(app)
    await server.start_server()
    try:
        async with aiohttp.ClientSession() as session:
            feed_url = str(server.make_url("/feed.xml"))
            yield session, f"{feed_url}?{query}" if query else feed_url
    finally:
        await server.close()


async def test_feed_is_fetched_with_the_login() -> None:
    """A feed behind a login is read with the login."""
    async with _serve_feed() as (session, feed_url):
        parsed = await get_podcastparser_dict(
            session=session, feed_url=feed_url, authorization=LOGIN
        )
    assert parsed["title"] == "Members Show"


async def test_signed_feed_url_reaches_the_host_unchanged() -> None:
    """A percent-encoded signature in the feed url is sent exactly as it was entered."""
    async with _serve_feed(query="token=a%2Fb%3D") as (session, feed_url):
        parsed = await get_podcastparser_dict(
            session=session, feed_url=feed_url, authorization=LOGIN
        )
    assert parsed["title"] == "Members Show"


async def test_feed_that_moved_to_another_host_is_fetched_with_the_login(
    https: ssl.SSLContext,
) -> None:
    """A feed redirected to another host is fetched there with the login once that host asks."""
    new_host_authorization: list[str | None] = []

    async def new_host(request: web.Request) -> web.Response:
        new_host_authorization.append(request.headers.get("Authorization"))
        if request.headers.get("Authorization") != LOGIN:
            return web.Response(status=401, headers={"WWW-Authenticate": "Basic"})
        return web.Response(body=FEED, content_type="application/rss+xml")

    new_app = web.Application()
    new_app.router.add_get("/feed.xml", new_host)
    new_server = TestServer(new_app)
    await new_server.start_server(ssl=https)
    new_feed_url = str(new_server.make_url("/feed.xml"))

    async def old_host(_request: web.Request) -> web.Response:
        raise web.HTTPMovedPermanently(new_feed_url)

    old_app = web.Application()
    old_app.router.add_get("/feed.xml", old_host)
    old_server = TestServer(old_app)
    await old_server.start_server()
    try:
        async with _client_session() as session:
            parsed = await get_podcastparser_dict(
                session=session,
                feed_url=str(old_server.make_url("/feed.xml")),
                authorization=LOGIN,
            )
    finally:
        await old_server.close()
        await new_server.close()

    assert parsed["title"] == "Members Show"
    assert new_host_authorization == [None, LOGIN]


async def test_feed_that_moved_and_rejects_the_login_is_asked_only_once_more(
    https: ssl.SSLContext,
) -> None:
    """A feed whose new host also rejects the login is retried once and reports a failed login."""
    new_host_authorization: list[str | None] = []

    async def new_host(request: web.Request) -> web.Response:
        new_host_authorization.append(request.headers.get("Authorization"))
        return web.Response(status=401, headers={"WWW-Authenticate": "Basic"})

    new_app = web.Application()
    new_app.router.add_get("/feed.xml", new_host)
    new_server = TestServer(new_app)
    await new_server.start_server(ssl=https)
    new_feed_url = str(new_server.make_url("/feed.xml"))

    async def old_host(_request: web.Request) -> web.Response:
        raise web.HTTPMovedPermanently(new_feed_url)

    old_app = web.Application()
    old_app.router.add_get("/feed.xml", old_host)
    old_server = TestServer(old_app)
    await old_server.start_server()
    try:
        async with _client_session() as session:
            with pytest.raises(LoginFailed):
                await get_podcastparser_dict(
                    session=session,
                    feed_url=str(old_server.make_url("/feed.xml")),
                    authorization=LOGIN,
                )
    finally:
        await old_server.close()
        await new_server.close()

    assert new_host_authorization == [None, LOGIN]


async def test_feed_that_moved_to_another_host_over_http_does_not_get_the_login() -> None:
    """A feed redirected to another host that asks for the login over http does not send it."""
    new_host_authorization: list[str | None] = []

    async def new_host(request: web.Request) -> web.Response:
        new_host_authorization.append(request.headers.get("Authorization"))
        return web.Response(status=401, headers={"WWW-Authenticate": "Basic"})

    new_app = web.Application()
    new_app.router.add_get("/feed.xml", new_host)
    new_server = TestServer(new_app)
    await new_server.start_server()
    new_feed_url = str(new_server.make_url("/feed.xml"))

    async def old_host(_request: web.Request) -> web.Response:
        raise web.HTTPMovedPermanently(new_feed_url)

    old_app = web.Application()
    old_app.router.add_get("/feed.xml", old_host)
    old_server = TestServer(old_app)
    await old_server.start_server()
    try:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(LoginFailed) as err:
                await get_podcastparser_dict(
                    session=session,
                    feed_url=str(old_server.make_url("/feed.xml")),
                    authorization=LOGIN,
                )
    finally:
        await old_server.close()
        await new_server.close()

    assert err.value.translation_key == "login_needs_https"
    assert new_host_authorization == [None]


async def test_feed_rejecting_the_login_raises_login_failed() -> None:
    """A feed that rejects the login reports a failed login, not an unavailable feed."""
    async with _serve_feed() as (session, feed_url):
        with pytest.raises(LoginFailed):
            await get_podcastparser_dict(
                session=session,
                feed_url=feed_url,
                authorization=WRONG_LOGIN,
            )


@pytest.mark.parametrize(
    ("stored", "submitted", "expected"),
    [
        pytest.param(
            {},
            {CONF_FEED_URL: "https://x/feed", CONF_USERNAME: "me", CONF_PASSWORD: "pw"},
            {CONF_FEED_URL: "https://x/feed", CONF_USERNAME: "me", CONF_PASSWORD: "pw"},
            id="new login",
        ),
        pytest.param(
            {CONF_FEED_URL: "https://x/feed", CONF_USERNAME: "me", CONF_PASSWORD: "pw"},
            {CONF_FEED_URL: "https://x/feed2", CONF_USERNAME: "me", CONF_PASSWORD: None},
            {CONF_FEED_URL: "https://x/feed2", CONF_USERNAME: "me", CONF_PASSWORD: "pw"},
            id="blank password keeps the stored one",
        ),
        pytest.param(
            {CONF_FEED_URL: "https://x/feed", CONF_USERNAME: "me", CONF_PASSWORD: "pw"},
            {CONF_FEED_URL: "https://x/feed", CONF_USERNAME: "", CONF_PASSWORD: ""},
            {CONF_FEED_URL: "https://x/feed", CONF_USERNAME: None, CONF_PASSWORD: None},
            id="cleared username removes the login",
        ),
    ],
)
def test_submitted_login_is_merged_into_setup_data(
    stored: dict[str, Any], submitted: dict[str, Any], expected: dict[str, Any]
) -> None:
    """The login fields are merged so a reconfigure does not need the password again."""
    setup_data = dict(stored)
    assert _apply_submitted_values(setup_data, submitted) is None
    assert setup_data == expected


@pytest.mark.parametrize(
    "feed_url",
    [
        "https://me:pw@example.com/feed.xml",
        "https://me@example.com/feed.xml",
        "me:pw@example.com/feed.xml",
    ],
)
def test_login_in_feed_url_is_refused(feed_url: str) -> None:
    """A login belongs in its own fields, as the feed url ends up in the podcast's id."""
    assert _validate_setup_data({CONF_FEED_URL: feed_url}) == "login_in_feed_url"


def test_feed_url_with_an_at_sign_in_its_path_is_accepted() -> None:
    """Only a login before the host is refused."""
    assert _validate_setup_data({CONF_FEED_URL: "https://example.com/@show/feed.xml"}) is None


@pytest.mark.parametrize(
    "feed_url",
    ["https://other/feed", "https://x:8443/feed", "http://x/feed"],
)
def test_stored_password_is_not_kept_for_another_site(feed_url: str) -> None:
    """A feed url on another host, port or protocol needs the password again."""
    setup_data = {CONF_FEED_URL: "https://x/feed", CONF_USERNAME: "me", CONF_PASSWORD: "pw"}
    submitted = {CONF_FEED_URL: feed_url, CONF_USERNAME: "me", CONF_PASSWORD: ""}

    assert _apply_submitted_values(setup_data, submitted) == "password_needed_for_new_site"
    assert setup_data == {**submitted, CONF_PASSWORD: None}

    submitted[CONF_PASSWORD] = "pw"
    assert _apply_submitted_values(setup_data, submitted) is None
    assert setup_data == submitted


def test_username_with_colon_is_refused() -> None:
    """Basic auth cannot carry a colon in the username."""
    setup_data = {CONF_FEED_URL: "https://example.com/feed.xml", CONF_USERNAME: "a:b"}
    assert _validate_setup_data(setup_data) == "username_has_colon"


def _store_feed_provider(mass: MusicAssistant) -> str:
    """Store a podcast feed provider with a login and return its instance id."""
    instance_id = "podcastfeed--test"
    mass._provider_manifests["podcastfeed"] = ProviderManifest(
        type=ProviderType.MUSIC,
        domain="podcastfeed",
        name="Podcast RSS Feed",
        description="",
        codeowners=[],
    )
    encrypt = mass.config.encrypt_string
    mass.config.set(
        f"{CONF_PROVIDERS}/{instance_id}",
        {
            "type": "music",
            "domain": "podcastfeed",
            "instance_id": instance_id,
            "enabled": True,
            "values": {},
            "setup_data": {
                CONF_FEED_URL: encrypt("https://example.com/feed.xml"),
                CONF_USERNAME: encrypt("me"),
                CONF_PASSWORD: encrypt("pw"),
            },
        },
    )
    return instance_id


async def _reconfigure(
    mass: MusicAssistant, instance_id: str, submitted: dict[str, str], refresh: AsyncMock
) -> SetupFlowStep:
    """Run a reconfigure of the feed provider with the given form values."""
    with (
        patch.object(mass.config, "_get_setup_flow_module", AsyncMock(return_value=setup_flow)),
        patch.object(mass, "load_provider_config", AsyncMock()),
        patch.object(setup_flow, "refresh_cached_podcast", refresh),
    ):
        step = await mass.config.reconfigure_provider(instance_id)
        return await mass.config.submit_setup_flow(
            step.flow_id, {CONF_FEED_URL: "https://example.com/feed.xml", **submitted}
        )


async def test_reconfigure_clearing_the_username_removes_the_stored_login(
    mass_minimal: MusicAssistant,
) -> None:
    """A login cleared on reconfigure is gone from the stored setup data, not kept by the merge."""
    instance_id = _store_feed_provider(mass_minimal)

    refresh = AsyncMock()

    await _reconfigure(mass_minimal, instance_id, {CONF_USERNAME: "", CONF_PASSWORD: ""}, refresh)

    assert refresh.await_args is not None
    assert refresh.await_args.kwargs["authorization"] is None
    setup_data = mass_minimal.config.get(f"{CONF_PROVIDERS}/{instance_id}/setup_data")
    assert setup_data[CONF_USERNAME] is None
    assert setup_data[CONF_PASSWORD] is None


async def test_reconfigure_with_a_new_login_reads_the_feed_with_it(
    mass_minimal: MusicAssistant,
) -> None:
    """A changed login is tried on the feed itself, not taken from the cached feed."""
    instance_id = _store_feed_provider(mass_minimal)
    refresh = AsyncMock()

    await _reconfigure(
        mass_minimal, instance_id, {CONF_USERNAME: "me", CONF_PASSWORD: "new"}, refresh
    )

    refresh.assert_awaited_once()
    assert refresh.await_args is not None
    assert refresh.await_args.kwargs["authorization"] == encode_basic_auth("me", "new")
    setup_data = mass_minimal.config.get(f"{CONF_PROVIDERS}/{instance_id}/setup_data")
    assert mass_minimal.config.decrypt_string(setup_data[CONF_PASSWORD]) == "new"


async def test_reconfigure_with_a_rejected_login_shows_an_error_and_keeps_the_old_one(
    mass_minimal: MusicAssistant,
) -> None:
    """A changed login the feed rejects is reported in the form and not stored."""
    instance_id = _store_feed_provider(mass_minimal)
    refresh = AsyncMock(side_effect=LoginFailed("rejected"))

    step = await _reconfigure(
        mass_minimal, instance_id, {CONF_USERNAME: "me", CONF_PASSWORD: "wrong"}, refresh
    )

    assert step.errors == {"base": "login_rejected"}
    setup_data = mass_minimal.config.get(f"{CONF_PROVIDERS}/{instance_id}/setup_data")
    assert mass_minimal.config.decrypt_string(setup_data[CONF_PASSWORD]) == "pw"


async def test_reconfigure_with_a_login_that_was_not_sent_says_so(
    mass_minimal: MusicAssistant,
) -> None:
    """A changed login that was kept back is not reported as rejected by the feed."""
    instance_id = _store_feed_provider(mass_minimal)
    refresh = AsyncMock(side_effect=LoginFailed("no https", translation_key="login_needs_https"))

    step = await _reconfigure(
        mass_minimal, instance_id, {CONF_USERNAME: "me", CONF_PASSWORD: "new"}, refresh
    )

    assert step.errors == {"base": "login_needs_https"}


async def test_reconfigure_keeping_the_login_does_not_read_the_feed(
    mass_minimal: MusicAssistant,
) -> None:
    """A reconfigure that leaves the login as it was does not download the feed."""
    instance_id = _store_feed_provider(mass_minimal)
    refresh = AsyncMock()

    await _reconfigure(mass_minimal, instance_id, {CONF_USERNAME: "me", CONF_PASSWORD: ""}, refresh)

    refresh.assert_not_awaited()


async def test_reconfigure_with_a_new_username_and_blank_password_uses_the_stored_password(
    mass_minimal: MusicAssistant,
) -> None:
    """A changed username with the password left blank is tried with the stored password."""
    instance_id = _store_feed_provider(mass_minimal)
    refresh = AsyncMock()

    await _reconfigure(
        mass_minimal, instance_id, {CONF_USERNAME: "someone", CONF_PASSWORD: ""}, refresh
    )

    assert refresh.await_args is not None
    assert refresh.await_args.kwargs["authorization"] == encode_basic_auth("someone", "pw")


async def test_reconfigure_with_an_unreachable_feed_shows_an_error(
    mass_minimal: MusicAssistant,
) -> None:
    """A feed that cannot be read with the changed login is reported in the form."""
    instance_id = _store_feed_provider(mass_minimal)
    refresh = AsyncMock(side_effect=ProviderUnavailableError("down"))

    step = await _reconfigure(
        mass_minimal, instance_id, {CONF_USERNAME: "me", CONF_PASSWORD: "new"}, refresh
    )

    assert step.errors == {"base": "feed_unavailable"}


async def test_reconfigure_to_another_site_does_not_send_it_the_stored_password(
    mass_minimal: MusicAssistant,
) -> None:
    """A feed moved to another site with the password left blank is not read or stored."""
    instance_id = _store_feed_provider(mass_minimal)
    refresh = AsyncMock()

    step = await _reconfigure(
        mass_minimal,
        instance_id,
        {CONF_FEED_URL: "https://other.com/feed.xml", CONF_USERNAME: "me", CONF_PASSWORD: ""},
        refresh,
    )

    assert step.errors == {"base": "password_needed_for_new_site"}
    refresh.assert_not_awaited()
