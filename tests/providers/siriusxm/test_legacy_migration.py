"""Test moving library radios saved by the pre-aiosxm provider onto current channels."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, Mock, call

import pytest
from aiosxm import SxmError
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ProviderType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import ProviderMapping, Radio
from music_assistant_models.provider import ProviderManifest

from music_assistant.providers.siriusxm.parsers import (
    is_legacy_channel_id,
    normalize_channel_name,
)
from music_assistant.providers.siriusxm.provider import SUPPORTED_FEATURES, SiriusXMProvider

from .conftest import CHANNEL_ID, XTRA_CHANNEL_ID, make_channel

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from aiosxm import Channel

    from music_assistant.mass import MusicAssistant

INSTANCE_ID = "siriusxm--test123"
HALL_ID = "c46c9810-6274-a715-a8b9-de9d4ac33873"


def make_library_radio(
    db_id: str, name: str, *item_ids: str, available: bool = True, in_library: bool = True
) -> Radio:
    """Build a library radio holding the given SiriusXM mappings."""
    return Radio(
        item_id=db_id,
        provider="library",
        name=name,
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain="siriusxm",
                provider_instance=INSTANCE_ID,
                available=available,
                in_library=in_library,
            )
            for item_id in item_ids
        },
    )


def make_provider_radio(name: str, *item_ids: str) -> Radio:
    """Build a radio as the provider lists it, to add to a real library."""
    radio = make_library_radio(item_ids[0], name, *item_ids)
    radio.provider = INSTANCE_ID
    return radio


@pytest.fixture
def catalog() -> list[Channel]:
    """Return a catalog with a linear, an abbreviated and an Xtra channel."""
    return [
        make_channel(CHANNEL_ID, "SiriusXM Hits 1"),
        make_channel(HALL_ID, "Symphony Hall", genre="Classical", channel_number="76"),
        replace(
            make_channel("b4d1e2f3-1111-2222-3333-444455556666", "Eighties on Eight"),
            title_short="80s on 8",
        ),
        make_channel(XTRA_CHANNEL_ID, "1st Wave Deep Cuts", "channel-xtra"),
    ]


@pytest.fixture(autouse=True)
def catalog_client(provider: SiriusXMProvider, catalog: list[Channel]) -> Mock:
    """Attach a client stub serving the fixture catalog."""
    client = Mock()
    client.get_channels = AsyncMock(return_value=catalog)
    provider.client = client
    return client


@pytest.fixture
def radio_controller(provider: SiriusXMProvider) -> Mock:
    """Stub the library radio controller."""
    controller = Mock()
    controller.library = []

    async def iter_library_items_by_prov_id(provider_instance: str) -> AsyncGenerator[Radio]:
        assert provider_instance == INSTANCE_ID
        for radio in controller.library:
            yield radio

    controller.iter_library_items_by_prov_id = iter_library_items_by_prov_id
    controller.add_provider_mapping = AsyncMock()
    controller.remove_provider_mapping = AsyncMock()
    controller.update_provider_mapping = AsyncMock()
    provider.mass.music.radio = controller
    return controller


async def test_matched_radio_moves_to_the_current_id(
    provider: SiriusXMProvider, radio_controller: Mock
) -> None:
    """The new mapping is added before the legacy one is removed, keeping in_library."""
    radio_controller.library = [
        make_library_radio("7", "Symphony Hall", "symphonyhall", in_library=False)
    ]
    order = Mock()
    order.attach_mock(radio_controller.add_provider_mapping, "add")
    order.attach_mock(radio_controller.remove_provider_mapping, "remove")

    await provider._migrate_legacy_radios()

    assert [c[0] for c in order.mock_calls] == ["add", "remove"]
    new_mapping = radio_controller.add_provider_mapping.await_args.args[1]
    assert radio_controller.add_provider_mapping.await_args.args[0] == "7"
    assert new_mapping.item_id == HALL_ID
    assert new_mapping.provider_instance == INSTANCE_ID
    assert new_mapping.in_library is False
    radio_controller.remove_provider_mapping.assert_awaited_once_with(
        "7", INSTANCE_ID, "symphonyhall"
    )
    radio_controller.update_provider_mapping.assert_not_awaited()


async def test_short_title_matches_ignoring_case_and_punctuation(
    provider: SiriusXMProvider, radio_controller: Mock
) -> None:
    """A legacy name can match the channel's short title."""
    radio_controller.library = [make_library_radio("8", "80s On 8!", "big80s")]

    await provider._migrate_legacy_radios()

    new_mapping = radio_controller.add_provider_mapping.await_args.args[1]
    assert new_mapping.item_id == "b4d1e2f3-1111-2222-3333-444455556666"


async def test_unmatched_radio_is_marked_unavailable_and_named(
    provider: SiriusXMProvider, radio_controller: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """A radio with no match is kept but unavailable, and logged for re-adding."""
    radio_controller.library = [make_library_radio("9", "Trans-SiberianOrchRadio", "9612")]

    with caplog.at_level(logging.WARNING):
        await provider._migrate_legacy_radios()

    radio_controller.update_provider_mapping.assert_awaited_once_with(
        "9", INSTANCE_ID, "9612", available=False
    )
    radio_controller.add_provider_mapping.assert_not_awaited()
    radio_controller.remove_provider_mapping.assert_not_awaited()
    assert "Trans-SiberianOrchRadio" in caplog.text
    assert "re-add" in caplog.text


async def test_ambiguous_name_is_left_unmapped(
    provider: SiriusXMProvider, radio_controller: Mock, catalog: list[Channel]
) -> None:
    """A name that matches two channels is not guessed at."""
    catalog.append(make_channel("c0ffee00-1111-2222-3333-444455556666", "Symphony  Hall"))
    radio_controller.library = [make_library_radio("7", "Symphony Hall", "symphonyhall")]

    await provider._migrate_legacy_radios()

    radio_controller.add_provider_mapping.assert_not_awaited()
    radio_controller.update_provider_mapping.assert_awaited_once_with(
        "7", INSTANCE_ID, "symphonyhall", available=False
    )


async def test_xtra_match_is_left_unmapped(
    provider: SiriusXMProvider, radio_controller: Mock
) -> None:
    """An Xtra channel is a playlist now, so a radio cannot take its mapping."""
    radio_controller.library = [make_library_radio("3", "1st Wave Deep Cuts", "8244")]

    await provider._migrate_legacy_radios()

    radio_controller.add_provider_mapping.assert_not_awaited()
    radio_controller.update_provider_mapping.assert_awaited_once_with(
        "3", INSTANCE_ID, "8244", available=False
    )


async def test_already_unavailable_radio_is_not_logged_again(
    provider: SiriusXMProvider, radio_controller: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """A radio left unmapped on an earlier load is retried quietly."""
    radio_controller.library = [
        make_library_radio("9", "Trans-SiberianOrchRadio", "9612", available=False)
    ]

    with caplog.at_level(logging.WARNING):
        await provider._migrate_legacy_radios()

    radio_controller.update_provider_mapping.assert_not_awaited()
    assert "Trans-SiberianOrchRadio" not in caplog.text


async def test_unavailable_radio_is_migrated_once_the_catalog_matches(
    provider: SiriusXMProvider, radio_controller: Mock
) -> None:
    """An earlier miss is retried on every load."""
    radio_controller.library = [
        make_library_radio("7", "Symphony Hall", "symphonyhall", available=False)
    ]

    await provider._migrate_legacy_radios()

    radio_controller.remove_provider_mapping.assert_awaited_once_with(
        "7", INSTANCE_ID, "symphonyhall"
    )


async def test_current_ids_are_left_alone(
    provider: SiriusXMProvider, radio_controller: Mock, catalog_client: Mock
) -> None:
    """No catalog request is made when the library holds no legacy ids."""
    radio_controller.library = [make_library_radio("1", "SiriusXM Hits 1", CHANNEL_ID)]

    await provider._migrate_legacy_radios()

    catalog_client.get_channels.assert_not_awaited()
    radio_controller.add_provider_mapping.assert_not_awaited()
    radio_controller.update_provider_mapping.assert_not_awaited()


async def test_ids_the_catalog_serves_are_never_remapped(
    provider: SiriusXMProvider, radio_controller: Mock, catalog: list[Channel]
) -> None:
    """A non-UUID id that is in the catalog is current, not legacy."""
    catalog.append(make_channel("rock-1", "Classic Rewind"))
    radio_controller.library = [make_library_radio("5", "Classic Rewind", "rock-1")]

    await provider._migrate_legacy_radios()

    radio_controller.add_provider_mapping.assert_not_awaited()
    radio_controller.remove_provider_mapping.assert_not_awaited()
    radio_controller.update_provider_mapping.assert_not_awaited()


async def test_catalog_failure_changes_nothing(
    provider: SiriusXMProvider, radio_controller: Mock, catalog_client: Mock
) -> None:
    """A failed catalog fetch is left for the next load rather than raised."""
    catalog_client.get_channels.side_effect = SxmError("offline")
    radio_controller.library = [make_library_radio("7", "Symphony Hall", "symphonyhall")]

    await provider._migrate_legacy_radios()

    radio_controller.add_provider_mapping.assert_not_awaited()
    radio_controller.update_provider_mapping.assert_not_awaited()


async def test_one_failing_radio_does_not_stop_the_rest(
    provider: SiriusXMProvider, radio_controller: Mock
) -> None:
    """An error on one radio is logged and the others still migrate."""
    radio_controller.library = [
        make_library_radio("7", "Symphony Hall", "symphonyhall"),
        make_library_radio("8", "80s on 8", "big80s"),
    ]
    radio_controller.add_provider_mapping.side_effect = [RuntimeError("db locked"), None]

    await provider._migrate_legacy_radios()

    assert radio_controller.add_provider_mapping.await_count == 2
    radio_controller.remove_provider_mapping.assert_has_awaits([call("8", INSTANCE_ID, "big80s")])


async def test_playing_a_legacy_id_asks_for_a_re_add(provider: SiriusXMProvider) -> None:
    """A legacy id that reaches playback says how to fix it."""
    with pytest.raises(MediaNotFoundError, match="re-add it"):
        await provider.get_channel("symphonyhall")
    with pytest.raises(MediaNotFoundError, match="not found"):
        await provider.get_channel("00000000-0000-0000-0000-000000000000")


def test_is_legacy_channel_id() -> None:
    """Pre-aiosxm ids were names and numbers; current ones are UUIDs."""
    assert is_legacy_channel_id("symphonyhall")
    assert is_legacy_channel_id("8244")
    assert not is_legacy_channel_id(CHANNEL_ID)


def test_normalize_channel_name() -> None:
    """Case, spacing and punctuation do not count."""
    assert normalize_channel_name("80s on 8") == normalize_channel_name("80S On-8!")
    assert normalize_channel_name("") == ""


@pytest.fixture
async def sxm_mass(
    music_mass: MusicAssistant, catalog: list[Channel]
) -> AsyncGenerator[tuple[MusicAssistant, SiriusXMProvider]]:
    """Return a library-only instance with a SiriusXM provider on a stub client."""
    config = ProviderConfig(
        values={},
        type=ProviderType.MUSIC,
        domain="siriusxm",
        instance_id=INSTANCE_ID,
        name="SiriusXM Test",
    )
    manifest = ProviderManifest(
        type=ProviderType.MUSIC,
        domain="siriusxm",
        name="SiriusXM",
        description="SiriusXM",
        codeowners=["@music-assistant"],
    )
    provider = SiriusXMProvider(music_mass, manifest, config, SUPPORTED_FEATURES)
    client = Mock()
    client.get_channels = AsyncMock(return_value=catalog)
    provider.client = client
    provider.channels_by_id = {}
    provider.available = True
    music_mass._providers[INSTANCE_ID] = provider
    # removing a mapping clears its stored audio analysis, which lives in streams
    music_mass.streams = MagicMock()
    music_mass.streams.audio_analysis.delete_audio_analysis = AsyncMock()
    try:
        yield music_mass, provider
    finally:
        music_mass._providers.pop(INSTANCE_ID, None)


async def _library_radios(mass: MusicAssistant) -> list[Radio]:
    return [radio async for radio in mass.music.radio.iter_library_items_by_prov_id(INSTANCE_ID)]


def _instance_ids(radio: Radio) -> set[str]:
    return {m.item_id for m in radio.provider_mappings if m.provider_instance == INSTANCE_ID}


async def test_migration_merges_a_synced_copy_into_the_old_row(
    sxm_mass: tuple[MusicAssistant, SiriusXMProvider],
) -> None:
    """The old row keeps its library id and absorbs a separately synced copy of the channel."""
    mass, provider = sxm_mass
    old = await mass.music.radio.add_item_to_library(make_provider_radio("80s on 8", "big80s"))
    synced = await mass.music.radio.add_item_to_library(
        make_provider_radio("Eighties on Eight", "b4d1e2f3-1111-2222-3333-444455556666")
    )
    assert old.item_id != synced.item_id

    await provider._migrate_legacy_radios()

    radios = await _library_radios(mass)
    assert [r.item_id for r in radios] == [old.item_id]
    assert _instance_ids(radios[0]) == {"b4d1e2f3-1111-2222-3333-444455556666"}


async def test_migration_drops_the_legacy_mapping_from_a_merged_row(
    sxm_mass: tuple[MusicAssistant, SiriusXMProvider],
) -> None:
    """A row that sync already gave the new id loses only its legacy mapping."""
    mass, provider = sxm_mass
    row = await mass.music.radio.add_item_to_library(
        make_provider_radio("Symphony Hall", "symphonyhall", HALL_ID)
    )

    await provider._migrate_legacy_radios()

    radios = await _library_radios(mass)
    assert [r.item_id for r in radios] == [row.item_id]
    assert _instance_ids(radios[0]) == {HALL_ID}


async def test_migration_marks_an_unmatched_row_unavailable(
    sxm_mass: tuple[MusicAssistant, SiriusXMProvider],
) -> None:
    """An unmatched row stays in the library with its mapping unavailable."""
    mass, provider = sxm_mass
    row = await mass.music.radio.add_item_to_library(
        make_provider_radio("Trans-SiberianOrchRadio", "9612")
    )

    await provider._migrate_legacy_radios()

    stored = await mass.music.radio.get_library_item(row.item_id)
    assert [m.available for m in stored.provider_mappings] == [False]
