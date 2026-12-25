"""Tests for music_assistant.helpers.util helpers."""

import asyncio
import codecs
import contextlib
import gc
import logging
import os
import socket
import threading
import time
from collections.abc import AsyncGenerator, Iterator
from itertools import pairwise
from pathlib import Path
from unittest.mock import MagicMock, patch

import ifaddr
import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import MediaType, ProviderTier, ProviderType
from music_assistant_models.errors import ProviderUnavailableError
from music_assistant_models.media_items import Album, ItemMapping, ProviderMapping, Track
from music_assistant_models.provider import ProviderManifest

from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.helpers import util
from music_assistant.helpers.util import (
    TaskManager,
    collect_cooperatively,
    detect_charset,
    get_folder_size,
    get_source_ip_for_target,
    guard_single_request,
    import_module_in_thread,
    install_package,
    is_port_in_use,
    join_task,
    load_provider_module,
    sanitize_http_header_value,
    select_free_port,
    try_parse_duration,
)
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from tests.common import collect_loop_errors

GUARDED_PROVIDER_ID = "test_guarded_prov"

# a CUE sheet as Russian rips ship them: ASCII keywords with only the titles in
# the local ANSI codepage (support #6093)
CYRILLIC_CUE = """REM GENRE "Punk Rock"
REM DATE 2002
PERFORMER "Король и Шут"
TITLE "Как в старой сказке"
FILE "CDImage.ape" WAVE
  TRACK 01 AUDIO
    TITLE "Проклятый старый дом"
    INDEX 01 00:00:00
"""


def _cue_sheet(performer: str, title: str, track: str) -> str:
    """Build a CUE sheet with the same ASCII-heavy shape as CYRILLIC_CUE."""
    return (
        'REM GENRE "Rock"\n'
        "REM DATE 1998\n"
        f'PERFORMER "{performer}"\n'
        f'TITLE "{title}"\n'
        'FILE "CDImage.ape" WAVE\n'
        "  TRACK 01 AUDIO\n"
        f'    TITLE "{track}"\n'
        "    INDEX 01 00:00:00\n"
    )


# the other codepages rippers wrote; every one of these sits next to a neighbour
# that decodes the same bytes into plausible but wrong text
LEGACY_CUES = {
    "cp1251": CYRILLIC_CUE,
    "koi8-r": _cue_sheet("Аквариум", "Русский альбом", "Никита Рязанский"),
    "cp1250": _cue_sheet("Kabát", "Šťastný člověk", "Zůstaň"),
    "cp1252": _cue_sheet("Björk", "Homogenic", "Jóga"),
    # the dotless i is what a detector has to get right to tell cp1254 from cp1252
    "cp1254": _cue_sheet("Barış Manço", "Mağusa'da", "Gülpembe"),  # noqa: RUF001
    "cp1253": _cue_sheet("Μίκης Θεοδωράκης", "Άξιον Εστί", "Ένα το χελιδόνι"),
    "cp1255": _cue_sheet("עידן רייכל", "הפרויקט של עידן רייכל", "בואי"),
    "cp1257": _cue_sheet("Prāta Vētra", "Lupatkājis", "Jūra"),
    # a multi-byte charset, where a wrong guess costs whole characters rather than
    # single letters
    "gbk": _cue_sheet("周杰伦", "叶惠美", "东风破"),
}


class TestDetectCharset:
    """detect_charset names the charset raw text has to be decoded with."""

    async def test_ascii_and_utf8_are_taken_as_utf8(self) -> None:
        """Anything that is already valid UTF-8 needs no detection."""
        assert await detect_charset(b'TITLE "Greatest Hits"') == "utf-8"
        assert await detect_charset(CYRILLIC_CUE.encode()) == "utf-8"

    async def test_byte_order_mark_is_stripped(self) -> None:
        """A UTF-8 BOM must not survive into the decoded text."""
        raw = codecs.BOM_UTF8 + CYRILLIC_CUE.encode()
        encoding = await detect_charset(raw)
        assert raw.decode(encoding) == CYRILLIC_CUE

    @pytest.mark.parametrize("charset", list(LEGACY_CUES))
    async def test_legacy_charsets_survive_a_round_trip(self, charset: str) -> None:
        """
        Text in a legacy charset comes back readable instead of as replacement chars.

        Mostly-ASCII files such as CUE sheets hold very little non-ASCII text, so the
        charset has to be resolved from a thin sample rather than given up on and
        decoded as UTF-8 (support #6093). The round trip is what is asserted, not the
        charset name, because neighbouring codepages decode these bytes identically.
        """
        source = LEGACY_CUES[charset]
        raw = source.encode(charset)
        assert raw.decode(await detect_charset(raw)) == source

    async def test_undetectable_data_uses_the_fallback(self) -> None:
        """Bytes that hold no readable text at all fall back to the given charset."""
        assert await detect_charset(b"\xff\x00\xff", fallback="cp1257") == "cp1257"

    async def test_declared_charset_wins_over_detection(self) -> None:
        """A charset the source declares itself beats guessing at the bytes."""
        raw = CYRILLIC_CUE.encode("cp1251")
        assert await detect_charset(raw, preferred="cp1251") == "cp1251"

    async def test_byte_order_mark_beats_the_declared_charset(self) -> None:
        """A source declaring plain utf-8 must not leave its own BOM in the text."""
        raw = codecs.BOM_UTF8 + CYRILLIC_CUE.encode()
        encoding = await detect_charset(raw, preferred="utf-8")
        assert raw.decode(encoding) == CYRILLIC_CUE

    async def test_unknown_declared_charset_is_ignored(self) -> None:
        """A charset name Python has no codec for must not reach decode()."""
        raw = CYRILLIC_CUE.encode("cp1251")
        encoding = await detect_charset(raw, preferred="utf8mb4")
        assert raw.decode(encoding) == CYRILLIC_CUE

    @pytest.mark.parametrize("charset", ["base64", "zlib", "rot_13", "idna", "undefined"])
    async def test_declared_charset_that_cannot_decode_text_is_ignored(self, charset: str) -> None:
        """A charset name that resolves to a codec but cannot decode text is ignored."""
        raw = CYRILLIC_CUE.encode("cp1251")
        encoding = await detect_charset(raw, preferred=charset)
        assert raw.decode(encoding) == CYRILLIC_CUE


class TestGetSourceIpForTarget:
    """get_source_ip_for_target reports the interface the routing table egresses from."""

    @pytest.mark.asyncio
    async def test_returns_routing_lookup_result(self) -> None:
        """The address the kernel picks for the target is handed back as-is."""
        with patch("music_assistant.helpers.util.socket.socket") as mock_socket:
            sock = mock_socket.return_value.__enter__.return_value
            sock.getsockname.return_value = ("10.10.20.106", 0)
            result = await get_source_ip_for_target("10.10.20.31")
        assert result == "10.10.20.106"

    @pytest.mark.asyncio
    async def test_returns_empty_string_when_unroutable(self) -> None:
        """A target with no route resolves to nothing rather than a guess."""
        with patch("music_assistant.helpers.util.socket.socket") as mock_socket:
            sock = mock_socket.return_value.__enter__.return_value
            sock.connect.side_effect = OSError("no route to host")
            result = await get_source_ip_for_target("10.10.20.31")
        assert result == ""


class TestSelectFreePort:
    """select_free_port hands out distinct ports even under concurrent calls."""

    @pytest.fixture(autouse=True)
    def _clear_reservations(self) -> Iterator[None]:
        """Ensure no port reservation state leaks between tests."""
        util._reserved_ports.clear()
        yield
        util._reserved_ports.clear()

    @pytest.mark.asyncio
    async def test_concurrent_calls_get_distinct_ports(self) -> None:
        """Instances starting simultaneously must not be handed the same port."""
        # All ports report free, mimicking instances that haven't bound yet.
        with patch("music_assistant.helpers.util.is_port_in_use", return_value=False):
            ports = await asyncio.gather(*(select_free_port(38800, 38900) for _ in range(5)))
        assert len(set(ports)) == len(ports)

    @pytest.mark.asyncio
    async def test_expired_reservation_is_reusable(self) -> None:
        """A reservation past its TTL is released so the port can be handed out again."""
        with patch("music_assistant.helpers.util.is_port_in_use", return_value=False):
            first = await select_free_port(38800, 38900)
            # force the reservation to look expired so the next call can reuse it
            util._reserved_ports[first] = 0.0
            second = await select_free_port(38800, 38900)
        assert first == second

    @pytest.mark.asyncio
    async def test_host_is_passed_to_port_probe(self) -> None:
        """A bind address is forwarded to the availability probe."""
        with patch("music_assistant.helpers.util.is_port_in_use", return_value=False) as probe:
            port = await select_free_port(38800, 38900, host="127.0.0.1")
        probe.assert_awaited_once_with(port, host="127.0.0.1")

    @pytest.mark.asyncio
    async def test_exhausted_range_error_mentions_inclusive_range(self) -> None:
        """The exhausted-range error names the searched range with an inclusive end."""
        with (
            patch("music_assistant.helpers.util.is_port_in_use", return_value=True),
            pytest.raises(OSError, match=r"38800-38809$"),
        ):
            await select_free_port(38800, 38810)


class TestIsPortInUse:
    """is_port_in_use can probe the exact address a server will bind."""

    @pytest.mark.asyncio
    async def test_bound_loopback_port_is_in_use(self) -> None:
        """An active IPv4 loopback listener is detected on that same address."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            assert await is_port_in_use(sock.getsockname()[1], host="127.0.0.1")

    @pytest.mark.asyncio
    async def test_released_loopback_port_is_free(self) -> None:
        """A port without a listener on the probed address is reported free."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        assert not await is_port_in_use(port, host="127.0.0.1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("host", "family"),
        [("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)],
    )
    async def test_host_selects_matching_address_family(
        self, host: str, family: socket.AddressFamily
    ) -> None:
        """A specific bind address is probed with its matching socket family."""
        with patch("music_assistant.helpers.util.socket.socket") as socket_mock:
            await is_port_in_use(38800, host=host)
        socket_mock.assert_called_once_with(family, socket.SOCK_STREAM)
        socket_mock.return_value.__enter__.return_value.bind.assert_called_once_with((host, 38800))


class TestImportModuleInThread:
    """import_module_in_thread imports off the event loop, one import at a time."""

    @pytest.mark.asyncio
    async def test_module_is_returned(self) -> None:
        """A relative module name is resolved against the given package."""
        assert await import_module_in_thread(".util", "music_assistant.helpers") is util

    @pytest.mark.asyncio
    async def test_concurrent_imports_are_serialized(self) -> None:
        """Concurrent calls never have two imports in flight (which can deadlock)."""
        in_flight = 0
        max_in_flight = 0

        def _slow_import(*_args: object) -> MagicMock:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            time.sleep(0.05)
            in_flight -= 1
            return MagicMock()

        with patch("music_assistant.helpers.util.importlib.import_module", _slow_import):
            await asyncio.gather(*(import_module_in_thread(f"module_{idx}") for idx in range(5)))

        assert max_in_flight == 1

    @pytest.mark.asyncio
    async def test_module_lock_collision_is_retried_once(self) -> None:
        """A deadlock reported by the import machinery is retried, not passed on."""
        module = MagicMock()
        attempts = 0

        def _import(*_args: object) -> MagicMock:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("deadlock detected by _ModuleLock('requests.structures')")
            return module

        with patch("music_assistant.helpers.util.importlib.import_module", _import):
            assert await import_module_in_thread("some_module") is module
        assert attempts == 2

    @pytest.mark.asyncio
    async def test_other_runtime_errors_are_not_retried(self) -> None:
        """An unrelated RuntimeError from the module body is passed on as-is."""
        with (
            patch(
                "music_assistant.helpers.util.importlib.import_module",
                side_effect=RuntimeError("boom"),
            ) as import_mock,
            pytest.raises(RuntimeError, match="boom"),
        ):
            await import_module_in_thread("some_module")
        assert import_mock.call_count == 1


def _sendspin_manifest(tier: ProviderTier = ProviderTier.CORE) -> ProviderManifest:
    """Return a provider manifest with one pinned requirement that carries an extra."""
    return ProviderManifest(
        type=ProviderType.PLAYER,
        domain="sendspin",
        name="Sendspin",
        description="",
        codeowners=[],
        tier=tier,
        requirements=["aiosendspin[server]==6.1.1"],
    )


class TestLoadProviderModule:
    """load_provider_module verifies pinned requirements before importing the provider."""

    @pytest.fixture(autouse=True)
    def _clear_checked_requirements(self) -> Iterator[None]:
        """Ensure no requirement-check state leaks between tests."""
        util._checked_requirements.clear()
        yield
        util._checked_requirements.clear()

    @pytest.mark.asyncio
    async def test_requirement_with_extras_not_reinstalled(self) -> None:
        """A requirement with extras is version-checked on the bare package name."""
        with (
            patch(
                "music_assistant.helpers.util.get_package_version", return_value="6.1.1"
            ) as version_mock,
            patch("music_assistant.helpers.util.install_package") as install_mock,
            patch("music_assistant.helpers.util.importlib.import_module"),
        ):
            await load_provider_module(_sendspin_manifest())
        version_mock.assert_awaited_once_with("aiosendspin")
        install_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_outdated_requirement_installed_with_extras_preserved(self) -> None:
        """An outdated requirement is (re)installed with the full requirement string."""
        with (
            patch("music_assistant.helpers.util.get_package_version", return_value="6.0.0"),
            patch("music_assistant.helpers.util.install_package") as install_mock,
            patch("music_assistant.helpers.util.importlib.import_module"),
        ):
            await load_provider_module(_sendspin_manifest())
        install_mock.assert_awaited_once_with("aiosendspin[server]==6.1.1")

    @pytest.mark.asyncio
    async def test_requirement_checked_only_once(self) -> None:
        """Repeated loads of the same provider don't re-run the version check."""
        with (
            patch(
                "music_assistant.helpers.util.get_package_version", return_value="6.1.1"
            ) as version_mock,
            patch("music_assistant.helpers.util.install_package") as install_mock,
            patch("music_assistant.helpers.util.importlib.import_module"),
        ):
            await load_provider_module(_sendspin_manifest())
            await load_provider_module(_sendspin_manifest())
        version_mock.assert_awaited_once()
        install_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failed_install_is_retried_on_next_load(self) -> None:
        """A failed install is not marked as checked, so the next load retries it."""
        with (
            patch("music_assistant.helpers.util.get_package_version", return_value=None),
            patch(
                "music_assistant.helpers.util.install_package",
                side_effect=RuntimeError("install failed"),
            ) as install_mock,
            patch("music_assistant.helpers.util.importlib.import_module"),
        ):
            with pytest.raises(RuntimeError):
                await load_provider_module(_sendspin_manifest())
            install_mock.side_effect = None
            await load_provider_module(_sendspin_manifest())
        assert install_mock.await_count == 2

    @pytest.mark.asyncio
    async def test_community_requirement_not_installed(self) -> None:
        """An outdated requirement of a community provider is left as it is."""
        with (
            patch(
                "music_assistant.helpers.util.get_package_version", return_value="6.0.0"
            ) as version_mock,
            patch("music_assistant.helpers.util.install_package") as install_mock,
            patch("music_assistant.helpers.util.importlib.import_module") as import_mock,
        ):
            module = await load_provider_module(_sendspin_manifest(ProviderTier.COMMUNITY))
        assert module is import_mock.return_value
        import_mock.assert_called_once_with(".sendspin", "music_assistant.providers")
        version_mock.assert_not_awaited()
        install_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_community_import_error_installs_nothing(self) -> None:
        """A community provider that fails to import raises without an install attempt."""
        with (
            patch("music_assistant.helpers.util.install_package") as install_mock,
            patch(
                "music_assistant.helpers.util.importlib.import_module",
                side_effect=ImportError("no module named aiosendspin"),
            ) as import_mock,
            pytest.raises(ImportError),
        ):
            await load_provider_module(_sendspin_manifest(ProviderTier.COMMUNITY))
        assert import_mock.call_count == 1
        install_mock.assert_not_awaited()


class TestInstallPackage:
    """Tests for install_package."""

    @pytest.mark.asyncio
    async def test_upgrade_targets_only_the_package(self) -> None:
        """Upgrade passes the requirement name, without extras, to --upgrade-package."""
        with patch(
            "music_assistant.helpers.util.check_output", return_value=(0, b"")
        ) as output_mock:
            await install_package("yt-dlp[default]", upgrade=True)
        args = list(output_mock.call_args.args)
        assert args[args.index("--upgrade-package") + 1] == "yt-dlp"
        assert args[-1] == "yt-dlp[default]"
        assert "--upgrade" not in args

    @pytest.mark.asyncio
    async def test_no_upgrade_by_default(self) -> None:
        """Without upgrade no upgrade flag is passed."""
        with patch(
            "music_assistant.helpers.util.check_output", return_value=(0, b"")
        ) as output_mock:
            await install_package("yt-dlp[default]")
        assert "--upgrade-package" not in output_mock.call_args.args


class TestGetIpAddresses:
    """get_ip_addresses caches the (expensive) adapter enumeration for a short while."""

    @pytest.fixture(autouse=True)
    def _clean_cache(self) -> Iterator[None]:
        """Run every test against an empty module-level cache."""
        util._ip_addresses_cache.clear()
        util._ip_addresses_pending.clear()
        yield
        util._ip_addresses_cache.clear()
        util._ip_addresses_pending.clear()

    @pytest.fixture
    def enumerate_mock(self) -> Iterator[MagicMock]:
        """Replace the blocking adapter enumeration with a counting fake."""
        with patch(
            "music_assistant.helpers.util._enumerate_ip_addresses",
            return_value=("192.168.1.10",),
        ) as mock:
            yield mock

    def test_falls_back_to_loopback_without_routable_addresses(self) -> None:
        """With no routable addresses at all, loopback is returned instead of an empty tuple."""
        with patch("music_assistant.helpers.util.ifaddr.get_adapters", return_value=[]):
            assert util._enumerate_ip_addresses(True, False) == ("127.0.0.1",)
            assert util._enumerate_ip_addresses(True, True) == ("127.0.0.1",)

    @pytest.mark.asyncio
    async def test_concurrent_callers_share_a_single_probe(self, enumerate_mock: MagicMock) -> None:
        """Concurrent callers within the TTL all get the result of one enumeration."""
        results = await asyncio.gather(*(util.get_ip_addresses() for _ in range(10)))
        assert all(result == ("192.168.1.10",) for result in results)
        assert enumerate_mock.call_count == 1

    @pytest.mark.asyncio
    async def test_sequential_calls_within_ttl_reuse_the_cache(
        self, enumerate_mock: MagicMock
    ) -> None:
        """A repeated call shortly after the first is served from the cache."""
        assert await util.get_ip_addresses() == ("192.168.1.10",)
        assert await util.get_ip_addresses() == ("192.168.1.10",)
        assert enumerate_mock.call_count == 1

    @pytest.mark.asyncio
    async def test_cache_is_kept_per_ipv6_flag(self, enumerate_mock: MagicMock) -> None:
        """include_ipv6 True/False are distinct probes (each cached separately)."""
        await util.get_ip_addresses(include_ipv6=False)
        await util.get_ip_addresses(include_ipv6=True)
        await util.get_ip_addresses(include_ipv6=True)
        assert enumerate_mock.call_count == 2

    @pytest.mark.asyncio
    async def test_expired_cache_triggers_a_new_probe(self, enumerate_mock: MagicMock) -> None:
        """Once the TTL passed, the next call enumerates the adapters again."""
        await util.get_ip_addresses()
        # age the cached entry beyond the TTL
        cached_at, addresses = util._ip_addresses_cache[False, False]
        util._ip_addresses_cache[False, False] = (
            cached_at - util.IP_ADDRESSES_CACHE_TTL - 1,
            addresses,
        )
        await util.get_ip_addresses()
        assert enumerate_mock.call_count == 2

    @pytest.mark.asyncio
    async def test_cancelled_caller_does_not_break_concurrent_callers(self) -> None:
        """Cancelling one caller must not cancel the shared probe for the others."""

        def slow_enumerate(_include_ipv6: bool, _publish_candidates_only: bool) -> tuple[str, ...]:
            time.sleep(0.1)
            return ("192.168.1.10",)

        with patch(
            "music_assistant.helpers.util._enumerate_ip_addresses",
            side_effect=slow_enumerate,
        ) as enumerate_mock:
            task_a = asyncio.create_task(util.get_ip_addresses())
            task_b = asyncio.create_task(util.get_ip_addresses())
            # let both callers await the (same) in-flight probe, then cancel one
            await asyncio.sleep(0.02)
            task_a.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task_a
            assert await task_b == ("192.168.1.10",)
        assert enumerate_mock.call_count == 1

    @pytest.mark.asyncio
    async def test_cancelled_caller_of_a_failing_probe_logs_no_loop_error(self) -> None:
        """A probe failing after a caller gave up is not reported to the loop handler."""
        release = threading.Event()

        def failing_enumerate(
            _include_ipv6: bool, _publish_candidates_only: bool
        ) -> tuple[str, ...]:
            release.wait()
            raise OSError("probe failed")

        with (
            collect_loop_errors() as reported,
            patch(
                "music_assistant.helpers.util._enumerate_ip_addresses",
                side_effect=failing_enumerate,
            ) as enumerate_mock,
        ):
            task_a = asyncio.create_task(util.get_ip_addresses())
            task_b = asyncio.create_task(util.get_ip_addresses())
            # let both callers await the (same) in-flight probe, then cancel one
            await asyncio.sleep(0)
            task_a.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task_a
            # release the probe only once the cancellation is fully processed, so the
            # failure reliably lands after the giving-up caller is gone
            release.set()
            with pytest.raises(OSError, match="probe failed"):
                await task_b

        assert enumerate_mock.call_count == 1
        assert reported == []

    @pytest.mark.asyncio
    async def test_sole_cancelled_caller_of_a_failing_probe_logs_no_loop_error(self) -> None:
        """A probe failing with no caller left to receive it is not reported either."""
        release = threading.Event()

        def failing_enumerate(
            _include_ipv6: bool, _publish_candidates_only: bool
        ) -> tuple[str, ...]:
            release.wait()
            raise OSError("probe failed")

        with (
            collect_loop_errors() as reported,
            patch(
                "music_assistant.helpers.util._enumerate_ip_addresses",
                side_effect=failing_enumerate,
            ),
        ):
            caller = asyncio.create_task(util.get_ip_addresses())
            await asyncio.sleep(0)
            probe = util._ip_addresses_pending[False, False]
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            release.set()
            await asyncio.wait((probe,))
            # drop the last reference so asyncio would report an unretrieved exception
            del probe
            gc.collect()
            await asyncio.sleep(0)

        assert reported == []


def _adapter(name: str, *ips: str) -> ifaddr.Adapter:
    """Build an adapter of the given name holding the given IPv4 addresses."""
    return ifaddr.Adapter(name, name, [ifaddr.IP(ip, 24, name) for ip in ips])


@contextlib.contextmanager
def _fake_adapters(*adapters: ifaddr.Adapter) -> Iterator[None]:
    """Enumerate the given adapters, with the primary-route probe failing on this host."""
    with (
        patch("music_assistant.helpers.util.ifaddr.get_adapters", return_value=list(adapters)),
        patch("music_assistant.helpers.util.socket.socket") as mock_socket,
    ):
        # without a primary route every address is ranked on its prefix alone, so the
        # outcome does not depend on the network the test host happens to sit on
        mock_socket.return_value.connect.side_effect = OSError
        yield


@pytest.mark.parametrize(
    ("local_ip", "target_ip", "expected"),
    [
        ("192.168.3.56", "192.168.3.20", True),
        # a player behind a router, as seen from a container on a bridged network
        ("172.17.0.2", "192.168.1.20", False),
        # not an address of this host
        ("192.168.9.9", "192.168.9.20", False),
        ("192.168.3.56", "speaker.local", False),
    ],
)
@pytest.mark.asyncio
async def test_is_on_local_subnet(local_ip: str, target_ip: str, expected: bool) -> None:
    """A target is on the subnet of a local address by the prefix of its interface."""
    adapters = [_adapter("eth0", "192.168.3.56"), _adapter("eth1", "172.17.0.2")]
    with patch("music_assistant.helpers.util.ifaddr.get_adapters", return_value=adapters):
        assert await util.is_on_local_subnet(local_ip, target_ip) is expected


class TestGetPublishIpCandidates:
    """get_publish_ip_candidates skips the addresses no local network device can reach."""

    @pytest.fixture(autouse=True)
    def _clean_cache(self) -> Iterator[None]:
        """Run every test against an empty module-level cache."""
        util._ip_addresses_cache.clear()
        util._ip_addresses_pending.clear()
        yield
        util._ip_addresses_cache.clear()
        util._ip_addresses_pending.clear()

    @pytest.mark.asyncio
    async def test_container_and_tunnel_addresses_are_left_out(self) -> None:
        """A HA OS host publishes its LAN address, not the docker bridges alongside it."""
        with _fake_adapters(
            _adapter("end0", "192.168.1.10"),
            _adapter("hassio", "172.30.32.1"),
            _adapter("docker0", "172.30.232.1"),
            _adapter("tailscale0", "100.64.0.1"),
        ):
            assert await util.get_publish_ip_candidates() == ("192.168.1.10",)

    @pytest.mark.asyncio
    async def test_real_lan_bridge_is_kept(self) -> None:
        """A host whose LAN lives on a bridge (Proxmox, Unraid, OpenWrt) still publishes it."""
        with _fake_adapters(
            _adapter("vmbr0", "192.168.1.10"),
            _adapter("br-lan", "10.0.0.5"),
            _adapter("br-1a2b3c4d5e6f", "172.18.0.1"),
        ):
            assert await util.get_publish_ip_candidates() == ("192.168.1.10", "10.0.0.5")

    @pytest.mark.asyncio
    async def test_host_behind_a_tunnel_only_still_publishes(self) -> None:
        """With nothing but a tunnel to offer, that tunnel beats publishing nothing."""
        with _fake_adapters(_adapter("wg0", "10.6.0.2")):
            assert await util.get_publish_ip_candidates() == ("10.6.0.2",)

    @pytest.mark.asyncio
    async def test_unfiltered_lookup_keeps_the_container_addresses(self) -> None:
        """get_ip_addresses is unaffected: the HA ingress site binds one of those bridges."""
        with _fake_adapters(
            _adapter("end0", "192.168.1.10"),
            _adapter("hassio", "172.30.32.1"),
        ):
            assert await util.get_ip_addresses() == ("192.168.1.10", "172.30.32.1")
            assert await util.get_publish_ip_candidates() == ("192.168.1.10",)


class TestJoinTask:
    """join_task waits for a task without adopting it, so a waiter never cancels the work."""

    @pytest.mark.asyncio
    async def test_returns_the_task_result(self) -> None:
        """A completed task hands its result to the waiter."""
        release = asyncio.Event()
        release.set()
        task = asyncio.create_task(_gated_task(release, "done"))
        assert await join_task(task) == "done"

    @pytest.mark.asyncio
    async def test_cancelled_waiter_leaves_the_task_running(self) -> None:
        """Cancelling one waiter must not disturb the task or the waiters that remain."""
        release = asyncio.Event()
        task = asyncio.create_task(_gated_task(release, "done"))
        waiter_a = asyncio.create_task(join_task(task))
        waiter_b = asyncio.create_task(join_task(task))
        await asyncio.sleep(0)
        waiter_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter_a

        release.set()
        assert await waiter_b == "done"
        assert not task.cancelled()

    @pytest.mark.asyncio
    async def test_cancelled_waiter_of_a_failing_task_logs_no_loop_error(self) -> None:
        """A task failing after a waiter gave up is not reported to the loop handler."""
        release = asyncio.Event()
        with collect_loop_errors() as reported:
            task = asyncio.create_task(_gated_task(release, "done", fail=True))
            waiter_a = asyncio.create_task(join_task(task))
            waiter_b = asyncio.create_task(join_task(task))
            await asyncio.sleep(0)
            waiter_a.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter_a
            # release the task only once the cancellation is fully processed, so the failure
            # reliably lands after the giving-up waiter is gone
            release.set()
            with pytest.raises(RuntimeError, match="task failed"):
                await waiter_b

        assert reported == []

    @pytest.mark.asyncio
    async def test_timeout_leaves_the_task_running(self) -> None:
        """Giving up on the timeout raises TimeoutError but keeps the task alive."""
        release = asyncio.Event()
        task = asyncio.create_task(_gated_task(release, "done"))
        with pytest.raises(TimeoutError):
            await join_task(task, timeout=0.01)
        assert not task.done()

        release.set()
        assert await task == "done"


class TestTaskManager:
    """TaskManager hands its tasks the name the caller gave, so its work is identifiable."""

    @pytest.mark.asyncio
    async def test_task_is_named_when_a_name_is_given(self, mass_minimal: MusicAssistant) -> None:
        """A name reaches the task, which is what the slow-callback warning reports."""

        async def _work() -> None:
            return

        async with TaskManager(mass_minimal) as manager:
            task = manager.create_task(_work(), "sync_provider_somewhere")
            assert task.get_name() == "sync_provider_somewhere"

    @pytest.mark.asyncio
    async def test_limited_task_is_named_too(self, mass_minimal: MusicAssistant) -> None:
        """The semaphore-limited entry point names its task the same way."""
        started = asyncio.Event()

        async def _work() -> None:
            started.set()

        async with TaskManager(mass_minimal, limit=1) as manager:
            await manager.create_task_with_limit(_work(), "sync_provider_elsewhere")
            await started.wait()
            assert [t.get_name() for t in manager._tasks] == ["sync_provider_elsewhere"]

    @pytest.mark.asyncio
    async def test_task_without_a_name_is_left_to_asyncio(
        self, mass_minimal: MusicAssistant
    ) -> None:
        """Without a name asyncio numbers the task, rather than a task id standing in."""

        async def _work() -> None:
            return

        async with TaskManager(mass_minimal) as manager:
            task = manager.create_task(_work())
            assert task.get_name().startswith("Task-")


class TestGetFolderSize:
    """get_folder_size adds up the files in a folder tree."""

    async def test_symlinks_are_not_followed(self, tmp_path: Path) -> None:
        """A symlink counts as itself, not as the (possibly huge) file it points to."""
        folder = tmp_path / "folder"
        (folder / "nested").mkdir(parents=True)
        (folder / "nested" / "file.bin").write_bytes(b"x" * 4096)
        (tmp_path / "outside.bin").write_bytes(b"x" * 1024 * 1024)
        (folder / "link.bin").symlink_to(tmp_path / "outside.bin")
        (folder / "broken.bin").symlink_to(tmp_path / "gone.bin")
        links = (folder / "link.bin").lstat().st_size + (folder / "broken.bin").lstat().st_size

        assert await get_folder_size(str(folder)) * (1 << 30) == 4096 + links

    async def test_excluded_folder_is_left_out(self, tmp_path: Path) -> None:
        """A folder inside the measured one can be left out, e.g. a cache inside the data."""
        (tmp_path / ".cache" / "images").mkdir(parents=True)
        (tmp_path / "data.db").write_bytes(b"x" * 4096)
        (tmp_path / ".cache" / "images" / "cover.jpg").write_bytes(b"x" * 1024)
        (tmp_path / ".cache-old").mkdir()
        (tmp_path / ".cache-old" / "kept.bin").write_bytes(b"x" * 512)

        size = await get_folder_size(str(tmp_path), exclude=(f"{tmp_path}/.cache/",))

        assert size * (1 << 30) == 4096 + 512

    async def test_vanished_file_is_skipped(self, tmp_path: Path) -> None:
        """A file removed while the folder is walked does not fail the measurement."""
        (tmp_path / "kept.bin").write_bytes(b"x" * 2048)
        (tmp_path / "journal.bin").write_bytes(b"x" * 100)
        real_lstat = os.lstat

        def _lstat(path: str) -> object:
            if path.endswith("journal.bin"):
                raise FileNotFoundError(path)
            return real_lstat(path)

        with patch.object(os, "lstat", _lstat):
            assert await get_folder_size(str(tmp_path)) * (1 << 30) == 2048


class TestSanitizeHttpHeaderValue:
    """sanitize_http_header_value strips characters aiohttp forbids in response headers."""

    def test_clean_value_unchanged(self) -> None:
        """A regular track name passes through untouched."""
        assert sanitize_http_header_value("AC/DC - Thunderstruck") == "AC/DC - Thunderstruck"

    def test_newline_and_carriage_return_replaced(self) -> None:
        """CR/LF (the classic header injection vector) are replaced with spaces."""
        assert sanitize_http_header_value("Artist -\r\nEvil: header") == "Artist -  Evil: header"

    def test_all_c0_control_chars_and_del_replaced(self) -> None:
        r"""
        Every char aiohttp's _FORBIDDEN_HEADER_CHARS_RE rejects is replaced.

        Regression test for https://github.com/music-assistant/support/issues/5791
        where a control char (other than \n, \r, \t) in a FLAC tag crashed
        serve_queue_item_stream with a 500.
        """
        for codepoint in [*range(0x20), 0x7F]:
            value = f"Artist - Some{chr(codepoint)}Track"
            sanitized = sanitize_http_header_value(value)
            assert sanitized == "Artist - Some Track", f"codepoint {codepoint:#04x} not replaced"

    def test_non_ascii_preserved(self) -> None:
        """Non-ASCII text is allowed in headers and must be preserved."""
        assert sanitize_http_header_value("Björk - Jóga") == "Björk - Jóga"

    def test_leading_trailing_whitespace_stripped(self) -> None:
        """Control chars at the edges don't leave dangling whitespace."""
        assert sanitize_http_header_value("\x00Artist - Track\x1f") == "Artist - Track"


class TestTryParseDuration:
    """try_parse_duration reads a duration string as a number of seconds."""

    def test_hours_minutes_seconds(self) -> None:
        """A full HH:MM:SS duration counts the hours."""
        assert try_parse_duration("12:34:56") == 45296.0

    def test_fractional_seconds(self) -> None:
        """The fraction after the seconds is kept."""
        assert try_parse_duration("00:01:02.500") == 62.5

    def test_comma_as_decimal_separator(self) -> None:
        """SubRip transcripts write the fraction after a comma."""
        assert try_parse_duration("00:01:02,500") == 62.5

    def test_hours_are_optional(self) -> None:
        """A WebVTT cue may leave out the hour part."""
        assert try_parse_duration("01:02.500") == 62.5

    def test_bare_seconds(self) -> None:
        """A duration without any colon is read as seconds."""
        assert try_parse_duration("62") == 62.0


class TestGuardSingleRequest:
    """guard_single_request collapses identical concurrent calls into a single request."""

    @pytest.mark.asyncio
    async def test_cancelled_caller_does_not_affect_others(
        self, mass_minimal: MusicAssistant
    ) -> None:
        """A caller giving up must not cancel the shared request for the other callers."""
        caller = _GuardedCaller(mass_minimal)
        calls = [asyncio.create_task(caller.fetch("123")) for _ in range(3)]
        # give the callers a chance to line up behind the same in-flight request
        await asyncio.sleep(0)
        assert caller.calls == 1

        calls[0].cancel()
        caller.release.set()
        results = await asyncio.gather(*calls, return_exceptions=True)

        assert isinstance(results[0], asyncio.CancelledError)
        assert results[1:] == ["result-123", "result-123"]
        assert caller.calls == 1

    @pytest.mark.asyncio
    async def test_callers_of_different_identities_do_not_share_a_request(
        self, mass_minimal: MusicAssistant
    ) -> None:
        """A request resolves per user and role, so only the same identity joins one flight."""
        caller = _GuardedCaller(mass_minimal)
        users = [
            User(user_id=name, username=name, role=role)
            for name, role in (("a", UserRole.USER), ("a", UserRole.USER), ("b", UserRole.USER))
        ]
        # the same account after a role change is a different identity as well
        users.append(User(user_id="a", username="a", role=UserRole.GUEST))

        async def fetch_as(user: User) -> str:
            set_current_user(user)
            return await caller.fetch("123")

        calls = [asyncio.create_task(fetch_as(user)) for user in users]
        await asyncio.sleep(0)
        assert caller.calls == 3
        caller.release.set()
        assert await asyncio.gather(*calls) == ["result-123"] * 4

    @pytest.mark.asyncio
    async def test_failure_reaches_the_caller_without_being_logged(
        self, mass_minimal: MusicAssistant, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A failure raised at the caller is not also warned about as an unhandled one."""
        caller = _GuardedCaller(mass_minimal)
        caller.error = ProviderUnavailableError("some_provider is not available")
        caller.release.set()

        with pytest.raises(ProviderUnavailableError):
            await caller.fetch("123")

        # the task's done callback runs an iteration after the task itself finished
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not [
            record
            for record in caplog.records
            if record.levelno >= logging.WARNING and "Exception in task" in record.getMessage()
        ]

    @pytest.mark.asyncio
    async def test_argument_named_after_a_task_option_reaches_the_wrapped_method(
        self, mass_minimal: MusicAssistant
    ) -> None:
        """A parameter sharing its name with a create_task option is still passed through."""
        caller = _GuardedCaller(mass_minimal)
        caller.release.set()

        assert await caller.fetch_named(task_name="abc", task_id="123") == "abc-123"

    @pytest.mark.asyncio
    async def test_instances_get_their_own_request(self, mass_minimal: MusicAssistant) -> None:
        """Two objects of the same class each issue their own request."""
        first = _GuardedCaller(mass_minimal)
        second = _GuardedCaller(mass_minimal)
        calls = [
            asyncio.create_task(first.fetch("123")),
            asyncio.create_task(second.fetch("123")),
        ]
        # both requests are in flight before either is released
        await asyncio.sleep(0)
        first.release.set()
        second.release.set()

        assert await asyncio.gather(*calls) == ["result-123", "result-123"]
        assert first.calls == 1
        assert second.calls == 1

    # mass.create_task pins its tasks to mass.loop, so the test must run on the loop the
    # class-scoped fixture was created on
    @pytest.mark.asyncio(loop_scope="class")
    async def test_controllers_sharing_a_method_get_their_own_request(
        self, music_mass_class: MusicAssistant
    ) -> None:
        """The same item id requested on two media controllers resolves per media type."""
        provider = _GatedMusicProvider()
        with patch.object(music_mass_class, "get_provider", return_value=provider):
            album_calls = [
                asyncio.create_task(
                    music_mass_class.music.albums.get_provider_item("123", GUARDED_PROVIDER_ID)
                )
                for _ in range(2)
            ]
            track_call = asyncio.create_task(
                music_mass_class.music.tracks.get_provider_item("123", GUARDED_PROVIDER_ID)
            )
            await asyncio.sleep(0)
            provider.release.set()
            first_album, second_album = await asyncio.gather(*album_calls)
            track = await track_call

        assert isinstance(first_album, Album)
        assert isinstance(track, Track)
        # the two album callers shared a single request, the track caller got its own
        assert first_album is second_album
        assert provider.album_calls == 1
        assert provider.track_calls == 1

    @pytest.mark.asyncio
    async def test_equal_media_item_arguments_share_a_request(
        self, mass_minimal: MusicAssistant
    ) -> None:
        """Equal media items key the same however their set fields happen to iterate."""
        caller = _GuardedCaller(mass_minimal)
        mapping_ids = ("a", "b", "c", "d")
        calls = [
            asyncio.create_task(
                caller.fetch_item("123", fallback=_guarded_album("Album", mapping_ids))
            ),
            asyncio.create_task(
                caller.fetch_item("123", fallback=_guarded_album("Album", mapping_ids[::-1]))
            ),
        ]
        await asyncio.sleep(0)
        caller.release.set()

        assert await asyncio.gather(*calls) == [f"123-{GUARDED_PROVIDER_ID}-False-Album"] * 2
        assert caller.calls == 1

    @pytest.mark.asyncio
    async def test_media_item_arguments_key_on_their_uri(
        self, mass_minimal: MusicAssistant
    ) -> None:
        """Media items for the same provider item share a request, contents aside."""
        caller = _GuardedCaller(mass_minimal)
        calls = [
            asyncio.create_task(
                caller.fetch_item("123", fallback=_guarded_album("First", ("a", "b")))
            ),
            asyncio.create_task(
                caller.fetch_item("123", fallback=_guarded_album("Second", ("b", "a", "c")))
            ),
        ]
        await asyncio.sleep(0)
        caller.release.set()

        # both fallbacks describe item 123, so the second caller joins and is answered
        # with the fallback of the caller that started the request
        assert await asyncio.gather(*calls) == [f"123-{GUARDED_PROVIDER_ID}-False-First"] * 2
        assert caller.calls == 1

    @pytest.mark.asyncio
    async def test_item_mapping_and_full_item_get_their_own_request(
        self, mass_minimal: MusicAssistant
    ) -> None:
        """A mapping and a full item for one item resolve differently, so they never share."""
        caller = _GuardedCaller(mass_minimal)
        calls = [
            asyncio.create_task(caller.fetch_item("123", fallback=_guarded_album("Album", ("a",)))),
            asyncio.create_task(caller.fetch_item("123", fallback=_guarded_mapping("Mapping"))),
        ]
        await asyncio.sleep(0)
        caller.release.set()

        assert await asyncio.gather(*calls) == [
            f"123-{GUARDED_PROVIDER_ID}-False-Album",
            f"123-{GUARDED_PROVIDER_ID}-False-Mapping",
        ]
        assert caller.calls == 2

    @pytest.mark.asyncio
    async def test_calls_spelled_differently_share_a_request(
        self, mass_minimal: MusicAssistant
    ) -> None:
        """The same call shares a request however its arguments are spelled."""
        caller = _GuardedCaller(mass_minimal)
        calls = [
            asyncio.create_task(caller.fetch_item("123")),
            asyncio.create_task(caller.fetch_item("123", GUARDED_PROVIDER_ID)),
            asyncio.create_task(
                caller.fetch_item("123", provider=GUARDED_PROVIDER_ID, force_refresh=False)
            ),
        ]
        await asyncio.sleep(0)
        caller.release.set()

        assert await asyncio.gather(*calls) == [f"123-{GUARDED_PROVIDER_ID}-False-None"] * 3
        assert caller.calls == 1

    @pytest.mark.asyncio
    async def test_arguments_containing_punctuation_do_not_collide(
        self, mass_minimal: MusicAssistant
    ) -> None:
        """Ids carrying punctuation must not run into the argument that follows them."""
        caller = _GuardedCaller(mass_minimal)
        calls = [
            asyncio.create_task(caller.fetch_item("a.b", "c")),
            asyncio.create_task(caller.fetch_item("a", "b.c")),
        ]
        await asyncio.sleep(0)
        caller.release.set()

        assert await asyncio.gather(*calls) == ["a.b-c-False-None", "a-b.c-False-None"]
        assert caller.calls == 2

    @pytest.mark.asyncio
    async def test_force_refresh_gets_its_own_request(self, mass_minimal: MusicAssistant) -> None:
        """A force refresh must issue its own request instead of joining a normal one."""
        caller = _GuardedCaller(mass_minimal)
        calls = [
            asyncio.create_task(caller.fetch_item("123")),
            asyncio.create_task(caller.fetch_item("123", force_refresh=True)),
        ]
        await asyncio.sleep(0)
        caller.release.set()

        assert await asyncio.gather(*calls) == [
            f"123-{GUARDED_PROVIDER_ID}-False-None",
            f"123-{GUARDED_PROVIDER_ID}-True-None",
        ]
        assert caller.calls == 2


class _GuardedCaller:
    """Minimal stand-in for a controller exposing a guarded request."""

    def __init__(self, mass: MusicAssistant) -> None:
        """
        Initialize the caller.

        :param mass: The MusicAssistant instance tracking the guarded request.
        """
        self.mass = mass
        self.calls = 0
        self.release = asyncio.Event()
        self.error: Exception | None = None

    @guard_single_request
    async def fetch(self, item_id: str) -> str:
        """Return the result for the given item id, once released."""
        self.calls += 1
        await self.release.wait()
        if self.error is not None:
            raise self.error
        return f"result-{item_id}"

    @guard_single_request
    async def fetch_named(self, task_name: str, task_id: str) -> str:
        """Return the arguments, which are named after options of mass.create_task."""
        self.calls += 1
        await self.release.wait()
        return f"{task_name}-{task_id}"

    @guard_single_request
    async def fetch_item(
        self,
        item_id: str,
        provider: str = GUARDED_PROVIDER_ID,
        force_refresh: bool = False,
        fallback: Album | ItemMapping | None = None,
    ) -> str:
        """Return the result for the given item id, once released."""
        self.calls += 1
        await self.release.wait()
        # the fallback is echoed so a caller receiving another caller's argument is visible
        return f"{item_id}-{provider}-{force_refresh}-{fallback.name if fallback else None}"


class _GatedMusicProvider(MusicProvider):
    """Minimal music provider returning items only once released."""

    def __init__(self) -> None:
        """Initialize the provider."""
        self.release = asyncio.Event()
        self.album_calls = 0
        self.track_calls = 0
        self.config = MagicMock()
        self.config.instance_id = GUARDED_PROVIDER_ID
        self.manifest = MagicMock()
        self.manifest.domain = GUARDED_PROVIDER_ID
        self.logger = MagicMock()

    async def get_album(self, prov_album_id: str) -> Album:
        """Return the album for the given provider album id."""
        self.album_calls += 1
        await self.release.wait()
        return Album(
            item_id=prov_album_id,
            provider=GUARDED_PROVIDER_ID,
            name="Album",
            provider_mappings={_provider_mapping(prov_album_id)},
        )

    async def get_track(self, prov_track_id: str) -> Track:
        """Return the track for the given provider track id."""
        self.track_calls += 1
        await self.release.wait()
        return Track(
            item_id=prov_track_id,
            provider=GUARDED_PROVIDER_ID,
            name="Track",
            provider_mappings={_provider_mapping(prov_track_id)},
        )


async def _gated_task(release: asyncio.Event, result: str, fail: bool = False) -> str:
    """
    Return (or raise) once the given event is set.

    :param release: Event that lets the task complete.
    :param result: Value to return.
    :param fail: Raise instead of returning the result.
    """
    await release.wait()
    if fail:
        raise RuntimeError("task failed")
    return result


def _guarded_album(name: str, mapping_ids: tuple[str, ...]) -> Album:
    """
    Build an album on the gated test provider to pass as a fallback argument.

    :param name: The album name.
    :param mapping_ids: The provider item ids to add as provider mappings.
    """
    return Album(
        item_id="123",
        provider=GUARDED_PROVIDER_ID,
        name=name,
        provider_mappings={_provider_mapping(item_id) for item_id in mapping_ids},
    )


def _guarded_mapping(name: str) -> ItemMapping:
    """
    Build an item mapping on the gated test provider to pass as a fallback argument.

    :param name: The item name.
    """
    return ItemMapping(
        media_type=MediaType.ALBUM,
        item_id="123",
        provider=GUARDED_PROVIDER_ID,
        name=name,
    )


def _provider_mapping(item_id: str) -> ProviderMapping:
    """
    Build a provider mapping for the gated test provider.

    :param item_id: The provider item id to map.
    """
    return ProviderMapping(
        item_id=item_id,
        provider_domain=GUARDED_PROVIDER_ID,
        provider_instance=GUARDED_PROVIDER_ID,
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Disc 1", True),
        ("disc1", True),
        ("CD2", True),
        ("cd 03", True),
        ("Disk 1", True),
        ("DVD1", True),
        ("Volume 2", True),
        ("Vol. 2", True),
        ("Album", False),
        ("weird-disc-name", False),
        ("", False),
    ],
)
def test_is_disc_dir(name: str, expected: bool) -> None:
    """Only a recognized disc/volume naming pattern is treated as a disc subfolder."""
    assert util.is_disc_dir(name) is expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("CD1", True),
        ("Disc 2", True),
        ("cd 03", True),
        ("DVD1", True),
        ("Album CD1", True),
        ("Album (Disc 2)", True),
        ("Hits Vol. 2", False),
        ("Volume 2", False),
        ("Bonus Disc", False),
        ("Disco 2000", False),
        ("ABCD 2", False),
        ("Album", False),
    ],
)
def test_has_numbered_disc(name: str, expected: bool) -> None:
    """A numbered CD, disc or DVD counts anywhere in a name, a volume never does."""
    assert util.has_numbered_disc(name) is expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("CD1", 1),
        ("Disc 2", 2),
        ("CD 02", 2),
        ("disk_3", 3),
        ("Disc 1 - The Early Years", 1),
        ("DVD1", 1),
        ("Vol. 2", None),
        ("Volume 2", None),
        ("Album CD1", None),
        ("Bonus Disc", None),
        ("Disco 2000", None),
        ("CD1a", None),
        ("Album", None),
    ],
)
def test_disc_folder_number(name: str, expected: int | None) -> None:
    """Only a name that starts with a numbered CD, disc or DVD gives its number."""
    assert util.disc_folder_number(name) == expected


_V2_FLAGS = "fpu cx16 lahf_lm popcnt sse3 ssse3 sse4_1 sse4_2"
_V2_FLAGS_WITH_PNI = "fpu cx16 lahf_lm popcnt pni ssse3 sse4_1 sse4_2"


@pytest.mark.parametrize(
    ("machine", "cpuinfo", "expected"),
    [
        ("x86_64", f"flags\t\t: {_V2_FLAGS}\n", False),
        ("x86_64", f"flags\t\t: {_V2_FLAGS.replace(' sse4_2', '')}\n", True),
        ("x86_64", f"flags\t\t: {_V2_FLAGS_WITH_PNI}\n", False),
        ("aarch64", "flags\t\t: fpu\n", False),
        ("x86_64", PermissionError(), False),
    ],
    ids=["all_v2_flags", "sse4_2_missing", "pni_as_sse3", "not_x86", "cpuinfo_unreadable"],
)
async def test_cpu_lacks_x86_64_v2(machine: str, cpuinfo: str | Exception, expected: bool) -> None:
    """Only an x86_64 CPU whose flags are readable and miss x86-64-v2 is reported."""
    with (
        patch("music_assistant.helpers.util.platform.machine", return_value=machine),
        patch.object(util, "Path") as path_mock,
    ):
        path_mock.return_value.read_text.side_effect = (
            [cpuinfo] if isinstance(cpuinfo, str) else cpuinfo
        )
        assert await util.cpu_lacks_x86_64_v2() is expected


async def test_collect_cooperatively_lets_other_tasks_run_between_items() -> None:
    """All items come back in order, with other tasks running between them."""
    turns = 0
    turns_per_item: list[int] = []

    async def _busy_task() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    async def _items() -> AsyncGenerator[int]:
        # never suspends on its own, like a provider building its listing from memory
        for item in range(5):
            turns_per_item.append(turns)
            yield item

    busy_task = asyncio.create_task(_busy_task())
    try:
        assert await collect_cooperatively(_items()) == [0, 1, 2, 3, 4]
    finally:
        busy_task.cancel()
    assert all(later > earlier for earlier, later in pairwise(turns_per_item)), turns_per_item
