"""Tests for playlist migration."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Iterator
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, PropertyMock, call, patch

import pytest
from music_assistant_models.enums import MediaType, PlaylistMatchPolicy, ProviderFeature
from music_assistant_models.errors import (
    InvalidDataError,
    ProviderUnavailableError,
    RateLimited,
    RetriesExhausted,
)
from music_assistant_models.media_items import Playlist, ProviderMapping, Radio, Track

from music_assistant.controllers.music import MusicController
from music_assistant.controllers.music.media.playlists import (
    _MIGRATION_RESOLVE_BATCH_SIZE,
    PlaylistController,
    _PlaylistMigrationTrackResult,
)
from music_assistant.controllers.music.media.tracks import (
    MAX_CONSECUTIVE_PROVIDER_FAILURES,
    ProviderMatchFailures,
    TrackProviderEnrichment,
    TrackProviderMatch,
    TrackProviderMatchResult,
)
from music_assistant.controllers.streams.stream_sources import (
    DEFAULT_POLICY,
    StreamSourceMode,
    StreamSourcePolicy,
)
from music_assistant.helpers.compare import TrackMatchConfidence
from music_assistant.helpers.throttle_retry import _give_up
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.plugin import PluginProvider

from .helpers import create_track


@pytest.fixture
async def music(mass_minimal: MusicAssistant) -> AsyncGenerator[MusicController]:
    """Return a music controller attached to the minimal mass instance."""
    controller = MusicController(mass_minimal)
    mass_minimal.music = controller
    yield controller
    if controller._database:
        await controller._database.close()


@pytest.fixture(autouse=True)
def default_stream_source_policy() -> Iterator[None]:
    """Run each migration under the default source selection settings."""
    with patch(
        "music_assistant.controllers.music.media.playlists.read_stream_source_policy",
        return_value=DEFAULT_POLICY,
    ):
        yield


def _playlist(
    item_id: str,
    name: str,
    provider_instance: str,
    provider_item_id: str,
) -> Playlist:
    """Build a provider-backed playlist."""
    return Playlist(
        item_id=item_id,
        provider="library",
        name=name,
        provider_mappings={
            ProviderMapping(
                item_id=provider_item_id,
                provider_domain=provider_instance.split("_", maxsplit=1)[0],
                provider_instance=provider_instance,
            )
        },
        owner="Test",
        is_editable=True,
    )


def test_migration_report_renders_substitutions_and_skips() -> None:
    """Migration reports summarize counts and item-level decisions as Markdown."""
    report = PlaylistController._build_migration_report(
        "Source",
        "Migrated",
        "Tidal",
        2,
        {
            "total": 3,
            "exact": 1,
            "same_recording": 1,
            "best_effort": 0,
            "skipped": 1,
            "ambiguous": 0,
            "rate_limited": 0,
            "library_matches": 1,
            "provider_matches": 0,
        },
        [("Artist - Song", "Artist - Song (Remaster)", "Same recording")],
        [("Artist - Missing", "No acceptable match")],
        [],
        completed=True,
        builtin_destination=False,
    )

    assert "## Playlist migration complete" in report
    assert "| Exact release | 1 |" in report
    assert "### Substitutions" in report
    assert "Artist - Missing" in report


def test_migration_report_caps_detail_rows() -> None:
    """Large migrations retain totals without creating unbounded task payloads."""
    skipped_tracks = [(f"Artist - Track {index}", "No acceptable match") for index in range(201)]
    report = PlaylistController._build_migration_report(
        "Source",
        "Migrated",
        "Tidal",
        0,
        {
            "total": 201,
            "exact": 0,
            "same_recording": 0,
            "best_effort": 0,
            "skipped": 201,
            "ambiguous": 0,
            "rate_limited": 0,
            "library_matches": 0,
            "provider_matches": 0,
        },
        [],
        skipped_tracks,
        [],
        completed=True,
        builtin_destination=False,
    )

    assert "_1 additional rows omitted._" in report
    assert "| Artist - Track 199 |" in report
    assert "| Artist - Track 200 |" not in report


@pytest.mark.parametrize(
    ("actual_target_ids", "confirmed_indexes", "destination_mismatch"),
    [
        (["tidal-a", "tidal-b"], {0, 1}, False),
        (["tidal-b"], {1}, False),
        (["tidal-b", "tidal-a"], {1}, True),
        (["tidal-a", "unexpected"], {0}, True),
    ],
)
def test_migration_reconciliation_preserves_order(
    actual_target_ids: list[str],
    confirmed_indexes: set[int],
    destination_mismatch: bool,
) -> None:
    """Migration verification distinguishes omissions from reordered or unexpected tracks."""
    source_a = create_track("spotify_1", "source-a")
    source_b = create_track("spotify_1", "source-b")
    target_a = create_track("tidal_1", "tidal-a")
    target_b = create_track("tidal_1", "tidal-b")
    target_results = [
        (
            source_a,
            _PlaylistMigrationTrackResult(
                track=target_a,
                mapping=next(iter(target_a.provider_mappings)),
                confidence=TrackMatchConfidence.EXACT,
            ),
        ),
        (
            source_b,
            _PlaylistMigrationTrackResult(
                track=target_b,
                mapping=next(iter(target_b.provider_mappings)),
                confidence=TrackMatchConfidence.EXACT,
            ),
        ),
    ]

    result = PlaylistController._reconcile_migration_results(
        actual_target_ids,
        target_results,
    )

    assert result == (confirmed_indexes, destination_mismatch)


async def test_migration_verification_retries_stale_provider_read(
    music: MusicController,
) -> None:
    """Destination verification retries until successful writes become visible."""
    source = create_track("spotify_1", "source")
    target = create_track("tidal_1", "target")
    target_results = [
        (
            source,
            _PlaylistMigrationTrackResult(
                track=target,
                mapping=next(iter(target.provider_mappings)),
                confidence=TrackMatchConfidence.EXACT,
            ),
        )
    ]
    responses = iter(((), (target,)))

    async def iter_tracks(*_args: object, **_kwargs: object) -> AsyncGenerator[Track]:
        for track in next(responses):
            yield track

    with (
        patch.object(music.playlists, "iter_tracks", iter_tracks),
        patch(
            "music_assistant.controllers.music.media.playlists._MIGRATION_VERIFY_RETRY_DELAYS",
            (1,),
        ),
        patch(
            "music_assistant.controllers.music.media.playlists.asyncio.sleep",
            AsyncMock(),
        ) as sleep,
    ):
        result = await music.playlists._verify_migration_results(
            "playlist",
            "tidal_1",
            target_results,
        )

    assert result == ({0}, False)
    sleep.assert_awaited_once_with(1)


async def test_provider_playlist_additions_are_batched_in_order() -> None:
    """Large playlist writes respect common provider request limits."""
    provider = MagicMock(spec=MusicProvider)
    provider.add_playlist_tracks = AsyncMock()
    track_ids = [str(index) for index in range(205)]

    await PlaylistController._add_provider_playlist_tracks(
        provider,
        "playlist",
        track_ids,
    )

    batches = [call.args[1] for call in provider.add_playlist_tracks.await_args_list]
    assert [len(batch) for batch in batches] == [100, 100, 5]
    assert [track_id for batch in batches for track_id in batch] == track_ids


async def test_migration_resolves_tracks_in_bounded_batches(
    music: MusicController,
) -> None:
    """Large playlists create at most five concurrent track resolutions."""
    source_playlist = _playlist("1", "Source", "spotify_1", "source")
    source_tracks = [create_track("spotify_1", f"source-{index}") for index in range(12)]
    destination_playlist = _playlist("2", "Migrated", "builtin", "migrated")
    builtin_provider = MagicMock(spec=MusicProvider)
    builtin_provider.instance_id = "builtin"
    builtin_provider.domain = "builtin"
    builtin_provider.name = "Music Assistant"
    builtin_provider.available = True
    source_provider = MagicMock(spec=MusicProvider)
    source_provider.instance_id = "spotify_1"
    source_provider.domain = "spotify"
    source_provider.available = True
    active_resolutions = 0
    max_active_resolutions = 0

    async def iter_source_tracks(*_args: object, **_kwargs: object) -> AsyncGenerator[Track]:
        for track in source_tracks:
            yield track

    async def enrich_track(
        track: Track,
        **_kwargs: object,
    ) -> TrackProviderEnrichment:
        nonlocal active_resolutions, max_active_resolutions
        active_resolutions += 1
        max_active_resolutions = max(
            max_active_resolutions,
            active_resolutions,
        )
        await asyncio.sleep(0)
        active_resolutions -= 1
        return TrackProviderEnrichment(
            track=track,
            matches=(),
            ambiguous_providers=(),
            failed_providers=(),
            used_library_item=False,
        )

    with (
        patch.object(
            music.playlists,
            "get_library_item",
            AsyncMock(return_value=source_playlist),
        ),
        patch.object(music.playlists, "iter_tracks", iter_source_tracks),
        patch.object(
            music.tracks,
            "enrich_provider_mappings",
            AsyncMock(side_effect=enrich_track),
        ),
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda provider_instance_id, **_kwargs: {
                "builtin": builtin_provider,
                "spotify_1": source_provider,
            }[provider_instance_id],
        ),
        patch.object(
            music.playlists,
            "_create_builtin_migration_playlist",
            AsyncMock(return_value=destination_playlist),
        ),
    ):
        await music.playlists._handle_migrate_playlist(
            source_playlist.item_id,
            "source",
            "spotify_1",
            builtin_provider.instance_id,
            "Migrated",
            PlaylistMatchPolicy.SAME_RECORDING,
            ("builtin", "spotify_1"),
        )

    assert max_active_resolutions == 5


async def test_migrate_playlist_queues_validated_task(
    music: MusicController,
) -> None:
    """The public command validates its destination and queues a managed task."""
    source_playlist = _playlist("1", "Source", "spotify_1", "source")
    target_provider = MagicMock(spec=MusicProvider)
    target_provider.instance_id = "tidal_1"
    target_provider.domain = "tidal"
    target_provider.name = "Tidal"
    target_provider.available = True
    target_provider.is_streaming_provider = True
    target_provider.supported_features = {
        ProviderFeature.PLAYLIST_CREATE,
        ProviderFeature.PLAYLIST_TRACKS_EDIT,
    }
    target_provider.supported_media_types = {MediaType.TRACK}
    source_provider = MagicMock(spec=MusicProvider)
    source_provider.instance_id = "spotify_1"
    source_provider.domain = "spotify"
    source_provider.available = True
    queued_task = MagicMock()
    tasks = MagicMock()
    tasks.run_background_task.return_value = queued_task

    with (
        patch.object(
            music.playlists,
            "get_library_item",
            AsyncMock(return_value=source_playlist),
        ),
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda provider_instance_id, **_kwargs: {
                "spotify_1": source_provider,
                "tidal_1": target_provider,
            }[provider_instance_id],
        ) as get_provider,
        patch.object(
            MusicController,
            "providers",
            new_callable=PropertyMock,
            return_value=[source_provider, target_provider],
        ),
        patch.object(
            music.mass,
            "tasks",
            tasks,
            create=True,
        ),
        patch.object(
            music.playlists,
            "_handle_migrate_playlist",
            AsyncMock(),
        ) as handle_migration,
    ):
        result = await music.playlists.migrate_playlist(
            source_playlist.item_id,
            destination_provider=target_provider.domain,
            name="Migrated",
            match_policy=PlaylistMatchPolicy.BEST_EFFORT,
        )
        await tasks.run_background_task.call_args.kwargs["handler"]()

    assert result is queued_task
    get_provider.assert_called_with(
        "spotify_1",
        return_unavailable=True,
    )
    assert "task_id" not in tasks.run_background_task.call_args.kwargs
    assert tasks.run_background_task.call_args.kwargs["metadata"]["match_policy"] == "best_effort"
    handle_migration.assert_awaited_once_with(
        "1",
        "source",
        "spotify_1",
        "tidal_1",
        "Migrated",
        PlaylistMatchPolicy.BEST_EFFORT,
        ("spotify_1", "tidal_1"),
        # no calling user, so the copy becomes a household playlist
        None,
    )


async def test_migrate_playlist_rejects_unavailable_destination_instance(
    music: MusicController,
) -> None:
    """An unavailable destination instance can not be selected by domain, even if loaded."""
    source_playlist = _playlist("1", "Source", "spotify_1", "source")
    unavailable_target = MagicMock(spec=MusicProvider)
    unavailable_target.instance_id = "tidal_1"
    unavailable_target.domain = "tidal"
    unavailable_target.available = False
    source_provider = MagicMock(spec=MusicProvider)
    source_provider.instance_id = "spotify_1"
    source_provider.domain = "spotify"
    source_provider.available = True

    with (
        patch.object(
            music.playlists,
            "get_library_item",
            AsyncMock(return_value=source_playlist),
        ),
        patch.object(
            MusicController,
            "providers",
            new_callable=PropertyMock,
            return_value=[source_provider, unavailable_target],
        ),
        pytest.raises(ProviderUnavailableError),
    ):
        await music.playlists.migrate_playlist(
            source_playlist.item_id,
            destination_provider="tidal",
        )


async def test_migrate_playlist_accepts_static_plugin_source(
    music: MusicController,
) -> None:
    """Static plugin playlists can be queued with untrusted source mappings."""
    source_playlist = _playlist("1", "Smart", "smart_playlist_1", "source")
    source_provider = MagicMock(spec=PluginProvider)
    source_provider.instance_id = "smart_playlist_1"
    source_provider.available = True
    target_provider = MagicMock(spec=MusicProvider)
    target_provider.instance_id = "tidal_1"
    target_provider.domain = "tidal"
    target_provider.name = "Tidal"
    target_provider.available = True
    target_provider.is_streaming_provider = True
    target_provider.supported_features = {
        ProviderFeature.PLAYLIST_CREATE,
        ProviderFeature.PLAYLIST_TRACKS_EDIT,
    }
    target_provider.supported_media_types = {MediaType.TRACK}
    tasks = MagicMock()

    with (
        patch.object(
            music.playlists,
            "get_library_item",
            AsyncMock(return_value=source_playlist),
        ),
        patch.object(
            MusicController,
            "providers",
            new_callable=PropertyMock,
            return_value=[target_provider],
        ),
        patch.object(
            music.mass,
            "get_provider",
            return_value=source_provider,
        ) as get_provider,
        patch.object(music.mass, "tasks", tasks, create=True),
        patch.object(
            music.playlists,
            "_handle_migrate_playlist",
            AsyncMock(),
        ) as handle_migration,
    ):
        await music.playlists.migrate_playlist(
            source_playlist.item_id,
            destination_provider="tidal_1",
        )
        await tasks.run_background_task.call_args.kwargs["handler"]()

    get_provider.assert_called_with(
        "smart_playlist_1",
        return_unavailable=True,
    )
    handle_migration.assert_awaited_once_with(
        "1",
        "source",
        "smart_playlist_1",
        "tidal_1",
        "Smart",
        PlaylistMatchPolicy.SAME_RECORDING,
        ("tidal_1",),
        None,
    )


async def test_migrate_playlist_rejects_filtered_source_provider(
    music: MusicController,
) -> None:
    """A deferred migration can not expand the initiating user's provider scope."""
    source_playlist = _playlist("1", "Source", "spotify_1", "source")
    source_provider = MagicMock(spec=MusicProvider)
    source_provider.instance_id = "spotify_1"
    source_provider.domain = "spotify"
    source_provider.available = True
    target_provider = MagicMock(spec=MusicProvider)
    target_provider.instance_id = "tidal_1"
    target_provider.domain = "tidal"
    target_provider.name = "Tidal"
    target_provider.available = True
    target_provider.is_streaming_provider = True
    target_provider.supported_features = {
        ProviderFeature.PLAYLIST_CREATE,
        ProviderFeature.PLAYLIST_TRACKS_EDIT,
    }
    target_provider.supported_media_types = {MediaType.TRACK}

    with (
        patch.object(
            music.playlists,
            "get_library_item",
            AsyncMock(return_value=source_playlist),
        ),
        patch.object(
            MusicController,
            "providers",
            new_callable=PropertyMock,
            return_value=[target_provider],
        ),
        patch.object(
            music.mass,
            "get_provider",
            return_value=source_provider,
        ),
        pytest.raises(ProviderUnavailableError, match="spotify_1"),
    ):
        await music.playlists.migrate_playlist(
            source_playlist.item_id,
            destination_provider=target_provider.instance_id,
        )


async def test_migrate_playlist_rejects_dynamic_source(
    music: MusicController,
) -> None:
    """A changing dynamic playlist can not be copied as a stable migration."""
    source_playlist = _playlist("1", "Dynamic", "spotify_1", "source")
    source_playlist.is_dynamic = True

    with (
        patch.object(
            music.playlists,
            "get_library_item",
            AsyncMock(return_value=source_playlist),
        ),
        pytest.raises(InvalidDataError, match="Dynamic playlists"),
    ):
        await music.playlists.migrate_playlist(source_playlist.item_id)


async def test_migration_handler_revalidates_dynamic_source(
    music: MusicController,
) -> None:
    """A queued migration stops if its source playlist becomes dynamic."""
    source_playlist = _playlist("1", "Dynamic", "spotify_1", "source")
    source_playlist.is_dynamic = True

    with (
        patch.object(
            music.playlists,
            "get_library_item",
            AsyncMock(return_value=source_playlist),
        ),
        pytest.raises(InvalidDataError, match="Dynamic playlists"),
    ):
        await music.playlists._handle_migrate_playlist(
            source_playlist.item_id,
            "source",
            "spotify_1",
            "tidal_1",
            "Migrated",
            PlaylistMatchPolicy.SAME_RECORDING,
            ("spotify_1", "tidal_1"),
        )


async def test_migration_handler_rejects_unavailable_destination_instance(
    music: MusicController,
) -> None:
    """A deferred migration can not switch to another destination account."""
    source_playlist = _playlist("1", "Source", "spotify_1", "source")
    unavailable_provider = MagicMock(spec=MusicProvider)
    unavailable_provider.instance_id = "qobuz_1"
    unavailable_provider.available = False
    outside_scope_provider = MagicMock(spec=MusicProvider)
    outside_scope_provider.instance_id = "qobuz_2"
    outside_scope_provider.available = True

    with (
        patch.object(
            music.playlists,
            "get_library_item",
            AsyncMock(return_value=source_playlist),
        ),
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda _provider_instance_id, return_unavailable=False: (
                unavailable_provider if return_unavailable else outside_scope_provider
            ),
        ),
        pytest.raises(ProviderUnavailableError, match="qobuz_1"),
    ):
        await music.playlists._handle_migrate_playlist(
            source_playlist.item_id,
            "source",
            "spotify_1",
            "qobuz_1",
            "Migrated",
            PlaylistMatchPolicy.SAME_RECORDING,
            ("qobuz_1", "spotify_1"),
        )


async def test_playlist_tracks_strict_provider_lookup_rejects_fallback(
    music: MusicController,
) -> None:
    """A strict playlist read can not switch to another provider account."""
    unavailable_provider = MagicMock(spec=MusicProvider)
    unavailable_provider.instance_id = "qobuz_1"
    unavailable_provider.available = False
    outside_scope_provider = MagicMock(spec=MusicProvider)
    outside_scope_provider.instance_id = "qobuz_2"
    outside_scope_provider.available = True

    with (
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda _provider_instance_id, return_unavailable=False: (
                unavailable_provider if return_unavailable else outside_scope_provider
            ),
        ),
    ):
        with pytest.raises(ProviderUnavailableError, match="qobuz_1"):
            await music.playlists.tracks("source", "qobuz_1", strict_provider_instance=True)
        with pytest.raises(ProviderUnavailableError, match="qobuz_1"):
            _ = [
                item
                async for item in music.playlists.iter_tracks(
                    "source",
                    "qobuz_1",
                    strict_provider_instance=True,
                )
            ]


async def test_create_playlist_strict_provider_lookup_rejects_fallback(
    music: MusicController,
) -> None:
    """Strict playlist creation can not switch to another provider account."""
    unavailable_provider = MagicMock(spec=MusicProvider)
    unavailable_provider.instance_id = "qobuz_1"
    unavailable_provider.available = False
    outside_scope_provider = MagicMock(spec=MusicProvider)
    outside_scope_provider.instance_id = "qobuz_2"
    outside_scope_provider.available = True

    with (
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda _provider_instance_id, return_unavailable=False: (
                unavailable_provider if return_unavailable else outside_scope_provider
            ),
        ),
        pytest.raises(ProviderUnavailableError),
    ):
        await music.playlists.create_playlist(
            "Migrated",
            provider_instance_or_domain="qobuz_1",
            strict_provider_instance=True,
        )


async def test_migration_reports_unsupported_source_items(
    music: MusicController,
) -> None:
    """Mixed playlists include unsupported entries in skipped totals and reports."""
    source_playlist = _playlist("1", "Source", "smart_playlist_1", "source")
    source_track = create_track("spotify_1", "track")
    source_radio = Radio(
        item_id="radio",
        provider="spotify_1",
        name="Test Radio",
        provider_mappings=set(),
    )
    destination_playlist = _playlist("2", "Migrated", "builtin", "migrated")
    builtin_provider = MagicMock(spec=MusicProvider)
    builtin_provider.instance_id = "builtin"
    builtin_provider.domain = "builtin"
    builtin_provider.name = "Music Assistant"
    builtin_provider.available = True
    source_provider = MagicMock(spec=PluginProvider)
    source_provider.instance_id = "smart_playlist_1"
    source_provider.domain = "smart_playlist"
    source_provider.available = True
    enrichment = TrackProviderEnrichment(
        track=source_track,
        matches=(),
        ambiguous_providers=(),
        failed_providers=(),
        used_library_item=False,
    )

    async def iter_source_items(*_args: object, **_kwargs: object) -> AsyncGenerator[Track | Radio]:
        yield source_track
        yield source_radio

    with (
        patch.object(
            music.playlists,
            "get_library_item",
            AsyncMock(return_value=source_playlist),
        ),
        patch.object(music.playlists, "iter_tracks", iter_source_items),
        patch.object(
            music.tracks,
            "enrich_provider_mappings",
            AsyncMock(return_value=enrichment),
        ) as enrich,
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda provider_instance_id, **_kwargs: {
                "builtin": builtin_provider,
                "smart_playlist_1": source_provider,
            }[provider_instance_id],
        ),
        patch.object(
            music.playlists,
            "_create_builtin_migration_playlist",
            AsyncMock(return_value=destination_playlist),
        ),
        patch(
            "music_assistant.controllers.music.media.playlists.report_current_task_failure"
        ) as report_failure,
        patch(
            "music_assistant.controllers.music.media.playlists.set_current_task_report"
        ) as set_report,
    ):
        await music.playlists._handle_migrate_playlist(
            source_playlist.item_id,
            "source",
            "smart_playlist_1",
            "builtin",
            "Migrated",
            PlaylistMatchPolicy.SAME_RECORDING,
            ("builtin", "spotify_1"),
        )

    report_failure.assert_called_once_with("Test Radio: radio entries are not supported")
    assert enrich.await_args is not None
    assert enrich.await_args.kwargs["trust_track_mappings"] is False
    final_report = set_report.call_args.args[0]
    assert "Migrated **1** of **2** playlist items" in final_report
    assert "| Skipped | 1 |" in final_report
    assert "### Skipped items" in final_report
    assert "Test Radio" in final_report


@pytest.mark.parametrize(
    (
        "duplicates_supported",
        "expected_target_ids",
        "actual_target_ids",
        "expected_verification_failures",
    ),
    [
        (
            True,
            ["tidal-one", "tidal-two", "tidal-one"],
            ["tidal-one", "tidal-two", "tidal-one"],
            [],
        ),
        (
            False,
            ["tidal-one", "tidal-two"],
            ["tidal-one", "tidal-two"],
            [],
        ),
        (
            True,
            ["tidal-one", "tidal-two", "tidal-one"],
            ["tidal-one", "tidal-one"],
            ["Test Artist - Test Track: tidal did not add this track in the expected order"],
        ),
        (
            True,
            ["tidal-one", "tidal-two", "tidal-one"],
            TimeoutError(),
            ["Could not verify destination playlist: Verification failed (TimeoutError)"],
        ),
        (
            True,
            ["tidal-one", "tidal-two", "tidal-one"],
            RetriesExhausted("Not retrying, asked to wait 3600 seconds"),
            ["Could not verify destination playlist: Not retrying, asked to wait 3600 seconds"],
        ),
        (
            True,
            ["tidal-one", "tidal-two", "tidal-one"],
            ["tidal-two", "tidal-one", "tidal-one"],
            [
                "Test Artist - Test Track: tidal did not add this track in the expected order",
                "Destination playlist contains unexpected or reordered tracks",
            ],
        ),
    ],
)
async def test_streaming_migration_handles_provider_duplicate_policy(  # noqa: PLR0915
    music: MusicController,
    duplicates_supported: bool,
    expected_target_ids: list[str],
    actual_target_ids: list[str] | Exception,
    expected_verification_failures: list[str],
) -> None:
    """A provider migration preserves supported duplicates and reports unsupported ones."""
    source_playlist = _playlist("1", "Source", "spotify_1", "source")
    source_one = create_track("spotify_1", "one")
    source_two = create_track("spotify_1", "two")
    source_missing = create_track("spotify_1", "missing")
    target_one = create_track("tidal_1", "tidal-one")
    target_two = create_track("tidal_1", "tidal-two")
    target_playlist = _playlist("2", "Migrated", "tidal_1", "target")
    target_provider = MagicMock(spec=MusicProvider)
    target_provider.instance_id = "tidal_1"
    target_provider.domain = "tidal"
    target_provider.name = "Tidal"
    target_provider.available = True
    target_provider.playlist_duplicates_supported = duplicates_supported
    target_provider.add_playlist_tracks = AsyncMock()
    source_provider = MagicMock(spec=MusicProvider)
    source_provider.instance_id = "spotify_1"
    source_provider.domain = "spotify"
    source_provider.available = True
    track_requests: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def iter_playlist_tracks(*args: object, **kwargs: object) -> AsyncGenerator[Track]:
        track_requests.append((args, kwargs))
        tracks: tuple[Track, ...]
        if args == ("source", "spotify_1"):
            tracks = (
                source_one,
                source_two,
                source_one,
                source_missing,
                source_missing,
            )
        else:
            if isinstance(actual_target_ids, Exception):
                raise actual_target_ids
            target_tracks = {
                "tidal-one": target_one,
                "tidal-two": target_two,
            }
            tracks = tuple(target_tracks[item_id] for item_id in actual_target_ids)
        for track in tracks:
            yield track

    matches = {
        "one": TrackProviderMatchResult(
            match=TrackProviderMatch(
                track=target_one,
                mapping=next(iter(target_one.provider_mappings)),
                confidence=TrackMatchConfidence.EXACT,
            )
        ),
        "two": TrackProviderMatchResult(
            match=TrackProviderMatch(
                track=target_two,
                mapping=next(iter(target_two.provider_mappings)),
                confidence=TrackMatchConfidence.LIKELY,
            )
        ),
        "missing": TrackProviderMatchResult(),
    }
    find_match = AsyncMock(side_effect=lambda track, *_args, **_kwargs: matches[track.item_id])

    with (
        patch.object(music.playlists, "get_library_item", AsyncMock(return_value=source_playlist)),
        patch.object(music.playlists, "iter_tracks", iter_playlist_tracks),
        patch.object(music.tracks, "get_library_match", AsyncMock(return_value=None)),
        patch.object(music.tracks, "find_provider_match", find_match),
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda provider_instance_id, **_kwargs: {
                "spotify_1": source_provider,
                "tidal_1": target_provider,
            }[provider_instance_id],
        ),
        patch.object(
            music.playlists,
            "create_playlist",
            AsyncMock(return_value=target_playlist),
        ) as create_playlist,
        patch.object(
            music.playlists,
            "_select_provider_id",
            return_value=("tidal_1", "target"),
        ),
        patch.object(music.playlists, "update_item_in_library", AsyncMock()),
        patch(
            "music_assistant.controllers.music.media.playlists.invalidate_listings", AsyncMock()
        ) as invalidate_listings,
        patch(
            "music_assistant.controllers.music.media.playlists._MIGRATION_VERIFY_RETRY_DELAYS",
            (),
        ),
        patch(
            "music_assistant.controllers.music.media.playlists.report_current_task_failure"
        ) as report_failure,
        patch(
            "music_assistant.controllers.music.media.playlists.set_current_task_report"
        ) as set_report,
    ):
        await music.playlists._handle_migrate_playlist(
            source_playlist.item_id,
            "source",
            "spotify_1",
            target_provider.instance_id,
            "Migrated",
            PlaylistMatchPolicy.SAME_RECORDING,
            ("spotify_1", "tidal_1"),
        )

    create_playlist.assert_awaited_once_with(
        "Migrated",
        media_types=[MediaType.TRACK],
        provider_instance_or_domain="tidal_1",
        strict_provider_instance=True,
    )
    assert track_requests == [
        (
            ("source", "spotify_1"),
            {"force_refresh": True, "strict_provider_instance": True},
        ),
        (
            ("target", "tidal_1"),
            {"force_refresh": True, "strict_provider_instance": True},
        ),
    ]
    target_provider.add_playlist_tracks.assert_awaited_once_with(
        "target",
        expected_target_ids,
    )
    # a listing of the destination read while the tracks were added is dropped
    invalidate_listings.assert_awaited_once_with(music.mass, target_playlist)
    assert find_match.await_count == 3
    assert all(
        call.kwargs["allowed_provider_instances"] == {"spotify_1", "tidal_1"}
        for call in find_match.await_args_list
    )
    expected_failures = [
        call("Test Artist - Test Track: no acceptable match"),
    ]
    if not duplicates_supported:
        expected_failures.append(
            call("Test Artist - Test Track: tidal does not support duplicate playlist entries")
        )
    expected_failures.extend(call(message) for message in expected_verification_failures)
    assert report_failure.call_args_list == expected_failures
    assert set_report.call_count == 2
    final_report = set_report.call_args.args[0]
    assert "### Skipped items" in final_report
    if actual_target_ids == ["tidal-one", "tidal-one"]:
        assert "### Substitutions" not in final_report


async def test_builtin_migration_keeps_all_enriched_mappings(
    music: MusicController,
) -> None:
    """A Music Assistant playlist stores every resolved mapping without deduplication."""
    source_playlist = _playlist("1", "Source", "spotify_1", "source")
    source = create_track("spotify_1", "one")
    enriched = deepcopy(source)
    tidal_mapping = ProviderMapping(
        item_id="tidal-one",
        provider_domain="tidal",
        provider_instance="tidal_1",
    )
    enriched.provider_mappings.add(tidal_mapping)
    builtin_provider = MagicMock(spec=MusicProvider)
    builtin_provider.instance_id = "builtin"
    builtin_provider.domain = "builtin"
    builtin_provider.name = "Music Assistant"
    builtin_provider.available = True
    source_provider = MagicMock(spec=MusicProvider)
    source_provider.instance_id = "spotify_1"
    source_provider.domain = "spotify"
    source_provider.available = True
    destination_playlist = _playlist("2", "Migrated", "builtin", "migrated")

    async def iter_source_tracks(*_args: object, **_kwargs: object) -> AsyncGenerator[Track]:
        yield source
        yield source

    enrichment = TrackProviderEnrichment(
        track=enriched,
        matches=(
            TrackProviderMatch(
                track=enriched,
                mapping=tidal_mapping,
                confidence=TrackMatchConfidence.LIKELY,
            ),
        ),
        ambiguous_providers=(),
        failed_providers=(),
        used_library_item=True,
    )

    with (
        patch.object(music.playlists, "get_library_item", AsyncMock(return_value=source_playlist)),
        patch.object(music.playlists, "iter_tracks", iter_source_tracks),
        patch.object(
            music.tracks,
            "enrich_provider_mappings",
            AsyncMock(return_value=enrichment),
        ) as enrich,
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda provider_instance_id, **_kwargs: {
                "builtin": builtin_provider,
                "spotify_1": source_provider,
            }[provider_instance_id],
        ),
        patch.object(
            music.playlists,
            "_create_builtin_migration_playlist",
            AsyncMock(return_value=destination_playlist),
        ) as create_builtin,
    ):
        await music.playlists._handle_migrate_playlist(
            source_playlist.item_id,
            "source",
            "spotify_1",
            builtin_provider.instance_id,
            "Migrated",
            PlaylistMatchPolicy.BEST_EFFORT,
            ("builtin", "spotify_1"),
        )

    enrich.assert_awaited_once_with(
        source,
        minimum_confidence=TrackMatchConfidence.LOOSE,
        provider_instance_ids={"builtin", "spotify_1"},
        trust_track_mappings=True,
        provider_failures=ProviderMatchFailures(),
        search_non_streaming_without_mapping=True,
        retry_local_title=True,
        skip_streaming_after_local_match=False,
    )
    assert create_builtin.await_args is not None
    entries = create_builtin.await_args.args[1]
    assert len(entries) == 2
    assert [{provider.domain for provider in entry.providers} for entry in entries] == [
        {"spotify", "tidal"},
        {"spotify", "tidal"},
    ]


async def test_builtin_resolution_does_not_return_unfiltered_track_on_failure(
    music: MusicController,
) -> None:
    """A failed enrichment can not serialize the original out-of-scope mappings."""
    source = create_track("spotify_1", "source")
    builtin_provider = MagicMock(spec=MusicProvider)
    builtin_provider.instance_id = "builtin"
    builtin_provider.domain = "builtin"
    builtin_provider.name = "Music Assistant"
    provider_failures = ProviderMatchFailures()

    with patch.object(
        music.tracks,
        "enrich_provider_mappings",
        AsyncMock(side_effect=TimeoutError()),
    ):
        result = await music.playlists._resolve_migration_track(
            source,
            builtin_provider,
            TrackMatchConfidence.LIKELY,
            {"builtin"},
            False,
            provider_failures,
        )

    assert result.track is None
    assert result.error == "Matching failed on Music Assistant (TimeoutError)"


@pytest.mark.parametrize(
    ("mode", "skip_streaming"),
    [
        pytest.param(StreamSourceMode.PREFER_LOCAL, True, id="prefer-local"),
        pytest.param(StreamSourceMode.BEST_QUALITY, False, id="best-quality"),
    ],
)
async def test_builtin_resolution_skips_streaming_search_only_when_preferring_local(
    music: MusicController,
    mode: StreamSourceMode,
    skip_streaming: bool,
) -> None:
    """With the Prefer local mode a local match ends the search for a track."""
    source = create_track("spotify_1", "source")
    builtin_provider = MagicMock(spec=MusicProvider)
    builtin_provider.instance_id = "builtin"
    builtin_provider.domain = "builtin"
    builtin_provider.name = "Music Assistant"
    enrich_provider_mappings = AsyncMock(
        return_value=TrackProviderEnrichment(
            track=source,
            matches=(),
            ambiguous_providers=(),
            failed_providers=(),
            used_library_item=False,
        )
    )

    with (
        patch.object(music.tracks, "enrich_provider_mappings", enrich_provider_mappings),
        patch(
            "music_assistant.controllers.music.media.playlists.read_stream_source_policy",
            return_value=StreamSourcePolicy(mode=mode),
        ),
    ):
        await music.playlists._resolve_migration_track(
            source,
            builtin_provider,
            TrackMatchConfidence.LIKELY,
            {"builtin", "spotify_1", "plex_1"},
            True,
            ProviderMatchFailures(),
        )

    assert enrich_provider_mappings.await_args is not None
    assert (
        enrich_provider_mappings.await_args.kwargs["skip_streaming_after_local_match"]
        is skip_streaming
    )


async def test_builtin_resolution_finds_local_copy_on_another_local_provider(
    music: MusicController,
) -> None:
    """A track whose own local source is disabled is found on another local provider."""
    # library row of a disabled filesystem provider, unrelated to the row of the Emby copy
    source = create_track("filesystem_1", "song.flac")
    source.provider = "library"
    source.item_id = "1"
    emby_track = create_track("emby_1", "emby-song")
    qobuz_track = create_track("qobuz_1", "qobuz-song")
    providers: dict[str, MagicMock] = {}
    for instance_id, domain, is_streaming in (
        ("emby_1", "emby", False),
        ("qobuz_1", "qobuz", True),
    ):
        provider = MagicMock(spec=MusicProvider)
        provider.name = domain
        provider.instance_id = instance_id
        provider.domain = domain
        provider.available = True
        provider.is_streaming_provider = is_streaming
        providers[instance_id] = provider
    builtin_provider = MagicMock(spec=MusicProvider)
    builtin_provider.instance_id = "builtin"
    builtin_provider.domain = "builtin"
    builtin_provider.name = "Music Assistant"
    searched: list[str] = []

    async def find_match(
        _track: Track, provider: MusicProvider, **_kwargs: object
    ) -> TrackProviderMatchResult:
        searched.append(provider.instance_id)
        match_track = emby_track if provider.instance_id == "emby_1" else qobuz_track
        return TrackProviderMatchResult(
            match=TrackProviderMatch(
                track=match_track,
                mapping=next(iter(match_track.provider_mappings)),
                confidence=TrackMatchConfidence.LIKELY,
            )
        )

    with (
        patch.object(music.tracks, "get_library_match", AsyncMock(return_value=source)),
        patch.object(music.tracks, "_get_full_track_album", AsyncMock(return_value=None)),
        patch.object(music.tracks, "find_provider_match", AsyncMock(side_effect=find_match)),
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda instance_id, **_kwargs: providers[instance_id],
        ),
        patch(
            "music_assistant.controllers.music.media.playlists.read_stream_source_policy",
            return_value=StreamSourcePolicy(mode=StreamSourceMode.PREFER_LOCAL),
        ),
    ):
        result = await music.playlists._resolve_migration_track(
            source,
            builtin_provider,
            TrackMatchConfidence.LIKELY,
            set(providers),
            False,
            ProviderMatchFailures(),
        )

    assert searched == ["emby_1"]
    assert result.track is not None
    assert {mapping.provider_instance for mapping in result.track.provider_mappings} == {"emby_1"}


async def test_builtin_migration_counts_only_skipped_tracks_as_rate_limited(
    music: MusicController,
) -> None:
    """A rate limit on an extra provider is a lookup issue for a track that is included."""
    source_playlist = _playlist("1", "Source", "spotify_1", "source")
    destination_playlist = _playlist("2", "Migrated", "builtin", "migrated")
    included = create_track("spotify_1", "included", name="Included")
    skipped = create_track("spotify_1", "skipped", name="Skipped")
    builtin_provider = MagicMock(spec=MusicProvider)
    builtin_provider.instance_id = "builtin"
    builtin_provider.domain = "builtin"
    builtin_provider.name = "Music Assistant"
    builtin_provider.available = True
    source_provider = MagicMock(spec=MusicProvider)
    source_provider.instance_id = "spotify_1"
    source_provider.domain = "spotify"
    source_provider.available = True

    async def iter_source_tracks(*_args: object, **_kwargs: object) -> AsyncGenerator[Track]:
        yield included
        yield skipped

    async def enrich_track(track: Track, **_kwargs: object) -> TrackProviderEnrichment:
        enriched = deepcopy(track)
        if track is skipped:
            # no mapping is left to store, so the track can not be included
            enriched.provider_mappings = set()
        return TrackProviderEnrichment(
            track=enriched,
            matches=(),
            ambiguous_providers=(),
            failed_providers=(),
            used_library_item=False,
            rate_limited_providers=("Tidal",),
        )

    with (
        patch.object(music.playlists, "get_library_item", AsyncMock(return_value=source_playlist)),
        patch.object(music.playlists, "iter_tracks", iter_source_tracks),
        patch.object(music.tracks, "enrich_provider_mappings", AsyncMock(side_effect=enrich_track)),
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda provider_instance_id, **_kwargs: {
                "builtin": builtin_provider,
                "spotify_1": source_provider,
            }[provider_instance_id],
        ),
        patch.object(
            music.playlists,
            "_create_builtin_migration_playlist",
            AsyncMock(return_value=destination_playlist),
        ),
        patch(
            "music_assistant.controllers.music.media.playlists.set_current_task_report"
        ) as set_report,
    ):
        await music.playlists._handle_migrate_playlist(
            source_playlist.item_id,
            "source",
            "spotify_1",
            builtin_provider.instance_id,
            "Migrated",
            PlaylistMatchPolicy.SAME_RECORDING,
            ("builtin", "spotify_1", "tidal_1"),
        )

    final_report = set_report.call_args.args[0]
    assert "| Included | 1 |" in final_report
    assert "| Skipped | 1 |" in final_report
    assert "| Rate limited | 1 |" in final_report
    # the lookup issue is listed for every track, included or not
    assert "| Test Artist - Included | Rate limited on Tidal |" in final_report
    assert "| Test Artist - Skipped | Rate limited on Tidal |" in final_report


def _migration_providers() -> tuple[MagicMock, MagicMock]:
    """Build a streaming source and destination provider pair for a migration."""
    source_provider = MagicMock(spec=MusicProvider)
    source_provider.instance_id = "spotify_1"
    source_provider.domain = "spotify"
    source_provider.name = "Spotify"
    source_provider.available = True
    target_provider = MagicMock(spec=MusicProvider)
    target_provider.instance_id = "tidal_1"
    target_provider.domain = "tidal"
    target_provider.name = "Tidal"
    target_provider.available = True
    target_provider.playlist_duplicates_supported = True
    target_provider.add_playlist_tracks = AsyncMock()
    return source_provider, target_provider


async def test_migration_lookup_error_marks_only_its_own_track(
    music: MusicController,
) -> None:
    """A lookup that fails for one track leaves the other tracks matching on the provider."""
    source_playlist = _playlist("1", "Source", "spotify_1", "source")
    destination_playlist = _playlist("2", "Migrated", "tidal_1", "target")
    source_provider, target_provider = _migration_providers()
    source_tracks = [
        create_track("spotify_1", f"source-{index}", name=f"Track {index}") for index in range(4)
    ]
    target_tracks = {
        f"source-{index}": create_track("tidal_1", f"tidal-{index}", name=f"Track {index}")
        for index in range(4)
    }
    matched_keys = ["source-0", "source-2", "source-3"]

    async def iter_playlist_tracks(*args: object, **_kwargs: object) -> AsyncGenerator[Track]:
        if args == ("source", "spotify_1"):
            for track in source_tracks:
                yield track
            return
        for key in matched_keys:
            yield target_tracks[key]

    async def find_match(
        track: Track, *_args: object, **_kwargs: object
    ) -> TrackProviderMatchResult:
        if track.item_id == "source-1":
            raise TimeoutError
        target = target_tracks[track.item_id]
        return TrackProviderMatchResult(
            match=TrackProviderMatch(
                track=target,
                mapping=next(iter(target.provider_mappings)),
                confidence=TrackMatchConfidence.EXACT,
            )
        )

    find_provider_match = AsyncMock(side_effect=find_match)

    with (
        patch.object(music.playlists, "get_library_item", AsyncMock(return_value=source_playlist)),
        patch.object(music.playlists, "iter_tracks", iter_playlist_tracks),
        patch.object(music.tracks, "get_library_match", AsyncMock(return_value=None)),
        patch.object(music.tracks, "find_provider_match", find_provider_match),
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda provider_instance_id, **_kwargs: {
                "spotify_1": source_provider,
                "tidal_1": target_provider,
            }[provider_instance_id],
        ),
        patch.object(
            music.playlists, "create_playlist", AsyncMock(return_value=destination_playlist)
        ),
        patch.object(music.playlists, "_select_provider_id", return_value=("tidal_1", "target")),
        patch.object(music.playlists, "update_item_in_library", AsyncMock()),
        patch("music_assistant.controllers.music.media.playlists.invalidate_listings", AsyncMock()),
        patch(
            "music_assistant.controllers.music.media.playlists.set_current_task_report"
        ) as set_report,
    ):
        await music.playlists._handle_migrate_playlist(
            source_playlist.item_id,
            "source",
            "spotify_1",
            target_provider.instance_id,
            "Migrated",
            PlaylistMatchPolicy.SAME_RECORDING,
            ("spotify_1", "tidal_1"),
        )

    assert find_provider_match.await_count == len(source_tracks)
    target_provider.add_playlist_tracks.assert_awaited_once_with(
        "target",
        [target_tracks[key].item_id for key in matched_keys],
    )
    final_report = set_report.call_args.args[0]
    assert "Test Artist - Track 1 | Matching failed on Tidal (TimeoutError)" in final_report
    assert "after an earlier failure" not in final_report


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(RateLimited("Tidal rate limit", backoff_time=120), id="rate-limited"),
        # what a provider behind the retry helper reports for a long Retry-After
        pytest.param(
            _give_up(RateLimited("Tidal rate limit", backoff_time=3600), 3600),
            id="given-up",
        ),
    ],
)
async def test_migration_holds_back_a_rate_limited_provider(
    music: MusicController,
    error: Exception,
) -> None:
    """A rate limit pauses the provider for the wait it asked for, without dropping it."""
    source_playlist = _playlist("1", "Source", "spotify_1", "source")
    destination_playlist = _playlist("2", "Migrated", "tidal_1", "target")
    source_provider, target_provider = _migration_providers()
    source_tracks = [
        create_track("spotify_1", f"source-{index}", name=f"Track {index}") for index in range(6)
    ]
    target_track = create_track("tidal_1", "tidal-match", name="Track 0")
    rate_limited = asyncio.Event()

    async def iter_playlist_tracks(*args: object, **_kwargs: object) -> AsyncGenerator[Track]:
        if args == ("source", "spotify_1"):
            for track in source_tracks:
                yield track
            return
        yield target_track

    async def find_match(
        track: Track, *_args: object, **_kwargs: object
    ) -> TrackProviderMatchResult:
        if track.item_id != "source-0":
            rate_limited.set()
            raise error
        # the match of the same batch answers only after the other track ran into the limit
        await rate_limited.wait()
        return TrackProviderMatchResult(
            match=TrackProviderMatch(
                track=target_track,
                mapping=next(iter(target_track.provider_mappings)),
                confidence=TrackMatchConfidence.EXACT,
            )
        )

    find_provider_match = AsyncMock(side_effect=find_match)

    with (
        patch.object(music.playlists, "get_library_item", AsyncMock(return_value=source_playlist)),
        patch.object(music.playlists, "iter_tracks", iter_playlist_tracks),
        patch.object(music.tracks, "get_library_match", AsyncMock(return_value=None)),
        patch.object(music.tracks, "find_provider_match", find_provider_match),
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda provider_instance_id, **_kwargs: {
                "spotify_1": source_provider,
                "tidal_1": target_provider,
            }[provider_instance_id],
        ),
        patch.object(
            music.playlists, "create_playlist", AsyncMock(return_value=destination_playlist)
        ),
        patch.object(music.playlists, "_select_provider_id", return_value=("tidal_1", "target")),
        patch.object(music.playlists, "update_item_in_library", AsyncMock()),
        patch("music_assistant.controllers.music.media.playlists.invalidate_listings", AsyncMock()),
        patch(
            "music_assistant.controllers.music.media.playlists.set_current_task_report"
        ) as set_report,
    ):
        await music.playlists._handle_migrate_playlist(
            source_playlist.item_id,
            "source",
            "spotify_1",
            target_provider.instance_id,
            "Migrated",
            PlaylistMatchPolicy.SAME_RECORDING,
            ("spotify_1", "tidal_1"),
        )

    # the match, then the track that ran into the limit; the rest, the next batch
    # included, are not asked at all
    assert find_provider_match.await_count == 2
    target_provider.add_playlist_tracks.assert_awaited_once_with("target", ["tidal-match"])
    final_report = set_report.call_args.args[0]
    # listed once per track, as a skipped item
    assert final_report.count("Rate limited on Tidal") == len(source_tracks) - 1
    assert f"| Rate limited | {len(source_tracks) - 1} |" in final_report
    # a rate limit is not a provider failure, so the breaker stays out of it
    assert "after an earlier failure" not in final_report


async def test_migration_drops_provider_after_consecutive_failures(
    music: MusicController,
) -> None:
    """A provider that keeps failing is no longer asked for the remaining tracks."""
    source_playlist = _playlist("1", "Source", "spotify_1", "source")
    source_provider, target_provider = _migration_providers()
    source_tracks = [
        create_track("spotify_1", f"source-{index}", name=f"Track {index}")
        for index in range(_MIGRATION_RESOLVE_BATCH_SIZE + 3)
    ]

    async def iter_playlist_tracks(*_args: object, **_kwargs: object) -> AsyncGenerator[Track]:
        for track in source_tracks:
            yield track

    find_provider_match = AsyncMock(side_effect=TimeoutError)

    with (
        patch.object(music.playlists, "get_library_item", AsyncMock(return_value=source_playlist)),
        patch.object(music.playlists, "iter_tracks", iter_playlist_tracks),
        patch.object(music.tracks, "get_library_match", AsyncMock(return_value=None)),
        patch.object(music.tracks, "find_provider_match", find_provider_match),
        patch.object(
            music.mass,
            "get_provider",
            side_effect=lambda provider_instance_id, **_kwargs: {
                "spotify_1": source_provider,
                "tidal_1": target_provider,
            }[provider_instance_id],
        ),
        patch(
            "music_assistant.controllers.music.media.playlists.set_current_task_report"
        ) as set_report,
        pytest.raises(InvalidDataError, match="No tracks could be migrated"),
    ):
        await music.playlists._handle_migrate_playlist(
            source_playlist.item_id,
            "source",
            "spotify_1",
            target_provider.instance_id,
            "Migrated",
            PlaylistMatchPolicy.SAME_RECORDING,
            ("spotify_1", "tidal_1"),
        )

    assert find_provider_match.await_count == MAX_CONSECUTIVE_PROVIDER_FAILURES
    analysis_report = set_report.call_args.args[0]
    assert "Matching unavailable on Tidal after an earlier failure" in analysis_report
