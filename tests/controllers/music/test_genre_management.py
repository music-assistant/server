"""Tests for the genre management commands: sources, tags, map, ignore and previews."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import EventType, MediaType
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.event import MassEvent
from music_assistant_models.media_items import Genre

from music_assistant.constants import (
    DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION,
    DB_TABLE_GENRE_MEDIA_ITEM_MAPPING,
    DB_TABLE_PROVIDER_MAPPINGS,
)
from music_assistant.controllers.music.media.genres import GenreController
from music_assistant.mass import MusicAssistant
from tests.controllers.music.test_genres import (
    _add_test_album,
    _add_test_track,
    _insert_scan_mapping,
    _make_genre,
    _set_album_genres,
    _set_track_genres,
)


@pytest.fixture(scope="class", name="mass")
def mass_fixture(music_mass_class: MusicAssistant) -> MusicAssistant:
    """Return the class-scoped database-only Music Assistant fixture."""
    return music_mass_class


@pytest.fixture
async def genre_ctrl(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> GenreController:
    """Get the genre controller from a running MusicAssistant instance."""
    monkeypatch.setattr(mass.cache, "delete", AsyncMock())
    # the tests write item tags straight to the database, without a sync to drop the cache
    mass.music.genres._invalidate_tag_index()
    return mass.music.genres


async def _mapped_genre_ids(mass: MusicAssistant, media_type: str, media_id: int) -> set[int]:
    """Return the ids of the genres a media item is mapped to."""
    rows = await mass.music.database.get_rows_from_query(
        f"SELECT genre_id FROM {DB_TABLE_GENRE_MEDIA_ITEM_MAPPING} "
        "WHERE media_type = :media_type AND media_id = :media_id",
        {"media_type": media_type, "media_id": media_id},
        limit=0,
    )
    return {int(row["genre_id"]) for row in rows}


async def _remove_from_library(mass: MusicAssistant, media_type: str, media_id: int) -> None:
    """Keep the item's row but take it out of the library."""
    await mass.music.database.update(
        DB_TABLE_PROVIDER_MAPPINGS,
        {"media_type": media_type, "item_id": media_id},
        {"in_library": 0},
    )


class TestGenreSources:
    """Tests for get_genre_sources_for_media_item."""

    async def test_tags_are_resolved_now_per_genre(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """Each mapped genre lists the item's tags that resolve to it, not the stored alias."""
        genre_a = await genre_ctrl.add_item_to_library(_make_genre("SrcGenreA"))
        genre_b = await genre_ctrl.add_item_to_library(_make_genre("SrcGenreB"))
        await genre_ctrl.add_alias(genre_a.item_id, "SrcTagA")
        track = await _add_test_track(mass, "Src Track")
        track_id = int(track.item_id)
        await _set_track_genres(mass, track_id, [" SrcTagA ", "srctaga", "SrcGenreB", "Unknown"])
        await _insert_scan_mapping(mass, int(genre_a.item_id), track_id, "srctaga")
        await _insert_scan_mapping(mass, int(genre_b.item_id), track_id, "SrcGenreB")
        await genre_ctrl.add_media_mapping(genre_b.item_id, MediaType.TRACK, track_id)

        sources = {
            source.genre_id: source
            for source in await genre_ctrl.get_genre_sources_for_media_item(
                MediaType.TRACK, track_id
            )
        }

        assert sources[int(genre_a.item_id)].tags == ["SrcTagA"]
        assert not sources[int(genre_a.item_id)].is_manual
        assert sources[int(genre_b.item_id)].tags == ["SrcGenreB"]
        assert sources[int(genre_b.item_id)].is_manual
        assert sources[int(genre_a.item_id)].to_dict() == {
            "genre_id": int(genre_a.item_id),
            "tags": ["SrcTagA"],
            "is_manual": False,
            "is_derived": False,
        }

    async def test_primary_name_wins_over_alias(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """A tag that is a genre's name resolves only to that genre."""
        named = await genre_ctrl.add_item_to_library(_make_genre("SrcNamed"))
        other = await genre_ctrl.add_item_to_library(_make_genre("SrcOther"))
        await genre_ctrl.add_alias(other.item_id, "SrcNamed")
        album = await _add_test_album(mass, "Src Album")
        await _set_album_genres(mass, int(album.item_id), ["SrcNamed"])
        for genre in (named, other):
            await genre_ctrl.add_media_mapping(genre.item_id, MediaType.ALBUM, album.item_id)

        sources = {
            source.genre_id: source.tags
            for source in await genre_ctrl.get_genre_sources_for_media_item(
                MediaType.ALBUM, album.item_id
            )
        }

        assert sources[int(named.item_id)] == ["SrcNamed"]
        assert sources[int(other.item_id)] == []

    async def test_bad_ids_return_empty(self, genre_ctrl: GenreController) -> None:
        """An unknown or malformed id returns an empty list."""
        assert await genre_ctrl.get_genre_sources_for_media_item(MediaType.TRACK, 987654) == []
        assert await genre_ctrl.get_genre_sources_for_media_item(MediaType.TRACK, "nope") == []


class TestTags:
    """Tests for get_tags."""

    async def test_counts_status_and_grouping(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """Tags are grouped by normalised form with counts per media type and a status."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("TgxMapped"))
        await genre_ctrl.add_alias(genre.item_id, "TgxViaAlias")
        excluded = await genre_ctrl.add_item_to_library(_make_genre("TgxIgnored"))
        await genre_ctrl.remove_item_from_library(excluded.item_id)
        track_one = await _add_test_track(mass, "Tgx Track 1")
        track_two = await _add_test_track(mass, "Tgx Track 2")
        album = await _add_test_album(mass, "Tgx Album")
        await _set_track_genres(mass, int(track_one.item_id), ["TgxMapped", "TgxViaAlias"])
        await _set_track_genres(mass, int(track_two.item_id), ["tgxmapped", "TgxIgnored", "TgxNew"])
        await _set_album_genres(mass, int(album.item_id), ["TgxMapped"])

        page = await genre_ctrl.get_tags(search="tgx")

        by_tag = {entry.tag.lower(): entry for entry in page.items}
        assert page.total == 4
        mapped = by_tag["tgxmapped"]
        assert mapped.tag == "TgxMapped"
        assert mapped.count == 3
        assert mapped.counts.to_dict() == {"track": 2, "album": 1, "artist": 0}
        assert mapped.status == "mapped"
        assert [(g.name, g.via) for g in mapped.genres] == [("TgxMapped", "name")]
        assert by_tag["tgxviaalias"].genres[0].via == "alias"
        assert by_tag["tgxignored"].status == "excluded"
        assert by_tag["tgxignored"].genres == []
        assert by_tag["tgxnew"].status == "unresolved"
        assert page.items[0].tag == "TgxMapped"
        assert set(mapped.to_dict()) == {"tag", "count", "counts", "genres", "status", "excluded"}
        assert set(mapped.genres[0].to_dict()) == {"genre_id", "name", "translation_key", "via"}

    async def test_cached_until_scan_finishes(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """Item tags are read once and again after a genre scan."""
        track = await _add_test_track(mass, "Tgc Track")
        await _set_track_genres(mass, int(track.item_id), ["TgcOne"])
        assert (await genre_ctrl.get_tags(search="tgc")).total == 1
        await _set_track_genres(mass, int(track.item_id), ["TgcOne", "TgcTwo"])

        cached = await genre_ctrl.get_tags(search="tgc")
        await genre_ctrl._scan_genre_mappings()
        scanned = await genre_ctrl.get_tags(search="tgc")

        assert cached.total == 1
        assert scanned.total == 2

    async def test_dropped_when_an_item_changes(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """An item event drops the cached tags, so an edit by hand shows up at once."""
        track = await _add_test_track(mass, "Tgu Track")
        await _set_track_genres(mass, int(track.item_id), ["TguOne"])
        assert (await genre_ctrl.get_tags(search="tgu")).total == 1
        await _set_track_genres(mass, int(track.item_id), ["TguOne", "TguTwo"])

        genre_ctrl._on_media_item_changed(
            MassEvent(EventType.MEDIA_ITEM_UPDATED, object_id=track.uri, data=track)
        )

        assert (await genre_ctrl.get_tags(search="tgu")).total == 2

    async def test_kept_when_a_genre_changes(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """A genre event keeps the cached tags, genres carry no tags."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("TgkGenre"))
        track = await _add_test_track(mass, "Tgk Track")
        await _set_track_genres(mass, int(track.item_id), ["TgkOne"])
        assert (await genre_ctrl.get_tags(search="tgk")).total == 1
        await _set_track_genres(mass, int(track.item_id), ["TgkOne", "TgkTwo"])

        genre_ctrl._on_media_item_changed(
            MassEvent(EventType.MEDIA_ITEM_UPDATED, object_id=genre.uri, data=genre)
        )

        assert (await genre_ctrl.get_tags(search="tgk")).total == 1

    async def test_paging_and_order(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """Name order is alphabetical and limit and offset page the result."""
        track = await _add_test_track(mass, "Tgp Track")
        await _set_track_genres(mass, int(track.item_id), ["TgpB", "TgpA", "TgpC"])

        page = await genre_ctrl.get_tags(search="TgP", order_by="name", limit=2, offset=1)

        assert page.total == 3
        assert [entry.tag for entry in page.items] == ["TgpB", "TgpC"]

    async def test_invalid_order_raises(self, genre_ctrl: GenreController) -> None:
        """An unknown order raises InvalidDataError."""
        with pytest.raises(InvalidDataError):
            await genre_ctrl.get_tags(order_by="size")

    async def test_genre_filter_and_unused_aliases(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """The genre filter keeps tags resolving to it and lists its aliases no item carries."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("TgfGenre"))
        other = await genre_ctrl.add_item_to_library(_make_genre("TgfOther"))
        await genre_ctrl.add_alias(genre.item_id, "TgfUsed")
        await genre_ctrl.add_alias(genre.item_id, "TgfShared")
        await genre_ctrl.add_alias(other.item_id, "TgfShared")
        await genre_ctrl.add_alias(genre.item_id, "Tgf-Unused")
        track = await _add_test_track(mass, "Tgf Track")
        await _set_track_genres(
            mass, int(track.item_id), ["tgf used", "TgfShared", "TgfOther", "TgfGenre"]
        )

        page = await genre_ctrl.get_tags(genre_id=int(genre.item_id), order_by="name")
        unfiltered = await genre_ctrl.get_tags(search="tgf")

        assert [entry.tag for entry in page.items] == ["tgf used", "TgfGenre", "TgfShared"]
        assert page.total == 3
        shared = next(entry for entry in page.items if entry.tag == "TgfShared")
        assert {g.name for g in shared.genres} == {"TgfGenre", "TgfOther"}
        assert page.unused_aliases == ["Tgf-Unused"]
        assert page.to_dict()["unused_aliases"] == ["Tgf-Unused"]
        assert unfiltered.unused_aliases == []
        assert unfiltered.total == 4

    async def test_counts_only_library_items(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """Items outside the library are not counted and their tags are not carried."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("TglGenre"))
        await genre_ctrl.add_alias(genre.item_id, "TglOnlyOutside")
        track = await _add_test_track(mass, "Tgl Track")
        album = await _add_test_album(mass, "Tgl Album")
        await _set_track_genres(mass, int(track.item_id), ["TglGenre"])
        await _set_album_genres(mass, int(album.item_id), ["TglGenre", "TglOnlyOutside"])
        await _remove_from_library(mass, "album", int(album.item_id))

        page = await genre_ctrl.get_tags(genre_id=int(genre.item_id))

        assert [(e.tag, e.count, e.counts.album) for e in page.items] == [("TglGenre", 1, 0)]
        assert page.unused_aliases == ["TglOnlyOutside"]
        assert await genre_ctrl._get_tag_spellings("tglonlyoutside") == ["TglOnlyOutside"]

    async def test_excluded_items_are_counted_apart(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """Excluded items are reported next to the counts, for that genre only, unless linked."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("TqeGenre"))
        await genre_ctrl.add_alias(genre.item_id, "TqeAlias")
        kept = await _add_test_track(mass, "Tqe Kept")
        excluded = await _add_test_track(mass, "Tqe Excluded")
        linked = await _add_test_track(mass, "Tqe Linked")
        for item in (kept, excluded, linked):
            await _set_track_genres(mass, int(item.item_id), ["TqeGenre"])
        album = await _add_test_album(mass, "Tqe Album")
        await _set_album_genres(mass, int(album.item_id), ["TqeAlias"])
        await genre_ctrl.add_media_mapping(genre.item_id, MediaType.TRACK, linked.item_id)
        # a manual link with a stale exclusion, as existing installs can hold
        for media_type, item_id in (
            ("track", excluded.item_id),
            ("track", linked.item_id),
            ("album", album.item_id),
        ):
            await mass.music.database.insert(
                DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION,
                {
                    "genre_id": int(genre.item_id),
                    "media_id": int(item_id),
                    "media_type": media_type,
                },
            )

        page = await genre_ctrl.get_tags(genre_id=int(genre.item_id))
        unfiltered = await genre_ctrl.get_tags(search="tqe")

        assert page.total == 2
        assert [(e.tag, e.count, e.excluded.to_dict()) for e in page.items] == [
            ("TqeGenre", 3, {"track": 1, "album": 0, "artist": 0}),
            ("TqeAlias", 1, {"track": 0, "album": 1, "artist": 0}),
        ]
        assert page.unused_aliases == []
        assert [(e.count, e.excluded.track) for e in unfiltered.items] == [(3, 0), (1, 0)]

    async def test_inherited_items(self, mass: MusicAssistant, genre_ctrl: GenreController) -> None:
        """Library items mapped by propagation are counted for the genre."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("TghGenre"))
        album = await _add_test_album(mass, "Tgh Album")
        outside = await _add_test_album(mass, "Tgh Outside")
        for item in (album, outside):
            await mass.music.database.insert(
                DB_TABLE_GENRE_MEDIA_ITEM_MAPPING,
                {
                    "genre_id": int(genre.item_id),
                    "media_id": int(item.item_id),
                    "media_type": "album",
                    "is_derived": 1,
                },
            )
        await _remove_from_library(mass, "album", int(outside.item_id))

        page = await genre_ctrl.get_tags(genre_id=int(genre.item_id))

        assert page.to_dict()["inherited"] == {"track": 0, "album": 1, "artist": 0}
        assert (await genre_ctrl.get_tags()).inherited.album == 0


class TestManualMappings:
    """Tests for the manual mapping and exclusion commands."""

    async def test_link_lifts_exclusion(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """A manual link removes the exclusion of the same pair."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("MmLinkGenre"))
        track = await _add_test_track(mass, "Mm Link Track")
        await genre_ctrl.exclude_genre_from_media_item(
            genre.item_id, MediaType.TRACK, track.item_id
        )

        await genre_ctrl.add_media_mapping(genre.item_id, MediaType.TRACK, track.item_id)

        assert not await mass.music.database.get_row(
            DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION, {"genre_id": int(genre.item_id)}
        )
        assert await _mapped_genre_ids(mass, "track", int(track.item_id)) == {int(genre.item_id)}

    async def test_each_write_signals_the_genre_once(
        self, mass: MusicAssistant, genre_ctrl: GenreController, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every command signals one update of the genre, also when removal excludes."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("MmSignalGenre"))
        album = await _add_test_album(mass, "Mm Signal Album")
        args = (genre.item_id, MediaType.ALBUM, album.item_id)
        signal = MagicMock()
        monkeypatch.setattr(mass, "signal_event", signal)

        async def _derive() -> None:
            await mass.music.database.insert(
                DB_TABLE_GENRE_MEDIA_ITEM_MAPPING,
                {
                    "genre_id": int(genre.item_id),
                    "media_id": int(album.item_id),
                    "media_type": "album",
                    "is_derived": 1,
                },
                allow_replace=True,
            )

        for command in (
            genre_ctrl.add_media_mapping,
            genre_ctrl.remove_media_mapping,
            genre_ctrl.exclude_genre_from_media_item,
            genre_ctrl.remove_genre_exclusion,
            # removing a derived mapping goes through the exclusion
            genre_ctrl.remove_media_mapping,
        ):
            if signal.call_count == 4:
                await _derive()
            await command(*args)
            event, uri, data = signal.call_args.args
            assert (event, uri, data.item_id) == (
                EventType.MEDIA_ITEM_UPDATED,
                genre.uri,
                genre.item_id,
            )
        assert signal.call_count == 5


class TestMapTag:
    """Tests for map_tag."""

    async def test_moves_tag_to_target_genres(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """The tag leaves its old genre, joins the targets and items follow at once."""
        old = await genre_ctrl.add_item_to_library(_make_genre("MtOld"))
        target_a = await genre_ctrl.add_item_to_library(_make_genre("MtTargetA"))
        target_b = await genre_ctrl.add_item_to_library(_make_genre("MtTargetB"))
        await genre_ctrl.add_alias(old.item_id, "MtTag")
        track = await _add_test_track(mass, "Mt Track")
        track_id = int(track.item_id)
        await _set_track_genres(mass, track_id, ["MtTag"])
        await _insert_scan_mapping(mass, int(old.item_id), track_id, "MtTag")

        result = await genre_ctrl.map_tag("MtTag", [int(target_a.item_id), int(target_b.item_id)])

        assert [genre.name for genre in result] == ["MtTargetA", "MtTargetB"]
        assert await _mapped_genre_ids(mass, "track", track_id) == {
            int(target_a.item_id),
            int(target_b.item_id),
        }
        old_after = await genre_ctrl.get_library_item(old.item_id)
        assert "MtTag" not in (old_after.genre_aliases or [])
        assert "MtTag" in (result[0].genre_aliases or [])

    async def test_refuses_name_of_another_genre(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """A tag that is another genre's name is refused and nothing changes."""
        named = await genre_ctrl.add_item_to_library(_make_genre("MtNamed"))
        target = await genre_ctrl.add_item_to_library(_make_genre("MtMergeTarget"))
        track = await _add_test_track(mass, "MtNamed Track")
        track_id = int(track.item_id)
        await _set_track_genres(mass, track_id, ["MtNamed"])
        await _insert_scan_mapping(mass, int(named.item_id), track_id, "MtNamed")

        with pytest.raises(InvalidDataError, match="Merge the genres"):
            await genre_ctrl.map_tag("MtNamed", [int(target.item_id)])

        assert await _mapped_genre_ids(mass, "track", track_id) == {int(named.item_id)}
        assert await genre_ctrl.get_library_item(named.item_id)

    async def test_rejects_non_music_and_ambiguous_targets(
        self, genre_ctrl: GenreController
    ) -> None:
        """Podcast genres and a genre name fanned out to several genres are refused."""
        podcast_genre = await genre_ctrl.add_item_to_library(
            Genre(
                item_id="0",
                provider="library",
                name="MtPodcastGenre",
                provider_mappings=set(),
                content_type=MediaType.PODCAST,
            )
        )
        music_genre = await genre_ctrl.add_item_to_library(_make_genre("MtMusicGenre"))
        other_genre = await genre_ctrl.add_item_to_library(_make_genre("MtOtherGenre"))
        with pytest.raises(InvalidDataError):
            await genre_ctrl.map_tag("MtTagPodcast", [int(podcast_genre.item_id)])
        with pytest.raises(InvalidDataError):
            await genre_ctrl.map_tag(
                "MtMusicGenre", [int(music_genre.item_id), int(other_genre.item_id)]
            )
        with pytest.raises(InvalidDataError):
            await genre_ctrl.map_tag("MtEmpty", [])


class TestTagToOwnGenre:
    """Tests for tag_to_own_genre."""

    async def test_creates_genre_and_maps_items(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """The tag leaves every genre, a new genre appears and items follow at once."""
        old = await genre_ctrl.add_item_to_library(_make_genre("TogOld"))
        await genre_ctrl.add_alias(old.item_id, "TogTag")
        track = await _add_test_track(mass, "Tog Track")
        track_id = int(track.item_id)
        await _set_track_genres(mass, track_id, ["TogTag"])
        await _insert_scan_mapping(mass, int(old.item_id), track_id, "TogTag")

        genre = await genre_ctrl.tag_to_own_genre("TogTag")

        assert genre.name == "TogTag"
        assert await _mapped_genre_ids(mass, "track", track_id) == {int(genre.item_id)}
        old_after = await genre_ctrl.get_library_item(old.item_id)
        assert "TogTag" not in (old_after.genre_aliases or [])
        page = await genre_ctrl.get_tags(search="TogTag")
        assert [(g.name, g.via) for g in page.items[0].genres] == [("TogTag", "name")]

    async def test_lifts_exclusion_of_ignored_tag(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """An ignored tag gets its excluded genre back and items are mapped to it."""
        track = await _add_test_track(mass, "TogIgn Track")
        track_id = int(track.item_id)
        await _set_track_genres(mass, track_id, ["TogIgn"])
        await genre_ctrl.ignore_tag("TogIgn")

        genre = await genre_ctrl.tag_to_own_genre("TogIgn")

        assert await _mapped_genre_ids(mass, "track", track_id) == {int(genre.item_id)}
        page = await genre_ctrl.get_tags(search="TogIgn")
        assert page.items[0].status == "mapped"

    async def test_reuses_existing_genre_and_keeps_exclusions(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """A genre with the tag as name is reused, excluded items stay out."""
        named = await genre_ctrl.add_item_to_library(_make_genre("TogNamed"))
        track = await _add_test_track(mass, "TogNamed Track")
        excluded_track = await _add_test_track(mass, "TogNamed Excluded Track")
        for item in (track, excluded_track):
            await _set_track_genres(mass, int(item.item_id), ["togNamed"])
        await mass.music.database.insert(
            DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION,
            {
                "genre_id": int(named.item_id),
                "media_id": int(excluded_track.item_id),
                "media_type": "track",
            },
        )

        genre = await genre_ctrl.tag_to_own_genre("TogNamed")

        assert genre.item_id == named.item_id
        assert await _mapped_genre_ids(mass, "track", int(track.item_id)) == {int(genre.item_id)}
        assert await _mapped_genre_ids(mass, "track", int(excluded_track.item_id)) == set()

    async def test_empty_tag_raises(self, genre_ctrl: GenreController) -> None:
        """An empty tag is refused."""
        with pytest.raises(InvalidDataError):
            await genre_ctrl.tag_to_own_genre("  ")


class TestIgnoreTag:
    """Tests for ignore_tag."""

    async def test_ignore(self, mass: MusicAssistant, genre_ctrl: GenreController) -> None:
        """An ignored tag leaves its genre and resolves to nothing."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("IgGenre"))
        await genre_ctrl.add_alias(genre.item_id, "IgTag")
        track = await _add_test_track(mass, "Ig Track")
        track_id = int(track.item_id)
        await _set_track_genres(mass, track_id, ["IgTag"])
        await _insert_scan_mapping(mass, int(genre.item_id), track_id, "IgTag")

        await genre_ctrl.ignore_tag("IgTag")
        await genre_ctrl.ignore_tag("IgTag")

        assert await _mapped_genre_ids(mass, "track", track_id) == set()
        refreshed = await genre_ctrl.get_library_item(genre.item_id)
        assert "IgTag" not in (refreshed.genre_aliases or [])
        page = await genre_ctrl.get_tags(search="IgTag")
        assert [(entry.tag, entry.status) for entry in page.items] == [("IgTag", "excluded")]

    async def test_ignore_genre_name_raises(self, genre_ctrl: GenreController) -> None:
        """A tag that is the name of a genre has to be handled by excluding that genre."""
        await genre_ctrl.add_item_to_library(_make_genre("IgNamedGenre"))
        with pytest.raises(InvalidDataError):
            await genre_ctrl.ignore_tag("IgNamedGenre")


class TestPreviewRemoveAlias:
    """Tests for preview_remove_alias."""

    async def test_counts_and_resolution(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """Leaving and staying items are counted and nothing changes."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("PrGenre"))
        other = await genre_ctrl.add_item_to_library(_make_genre("PrOther"))
        await genre_ctrl.add_alias(genre.item_id, "PrAlias")
        await genre_ctrl.add_alias(other.item_id, "PrAlias")
        staying = await _add_test_track(mass, "Pr Staying")
        leaving = await _add_test_track(mass, "Pr Leaving")
        album = await _add_test_album(mass, "Pr Album")
        await _set_track_genres(mass, int(staying.item_id), ["PrAlias", "PrGenre"])
        await _set_track_genres(mass, int(leaving.item_id), ["PrAlias"])
        await _set_album_genres(mass, int(album.item_id), ["PrAlias"])
        await _insert_scan_mapping(mass, int(genre.item_id), int(staying.item_id), "PrAlias")
        await _insert_scan_mapping(mass, int(genre.item_id), int(leaving.item_id), "PrAlias")
        await genre_ctrl.add_media_mapping(genre.item_id, MediaType.ALBUM, album.item_id, "PrAlias")

        preview = await genre_ctrl.preview_remove_alias(genre.item_id, "PrAlias")

        assert preview.to_dict() == {
            "leaving": {"track": 1, "album": 1, "artist": 0},
            "staying": {"track": 1, "album": 0, "artist": 0},
            "resolves_to_after": [
                {"genre_id": int(other.item_id), "name": "PrOther", "translation_key": "prother"}
            ],
            "becomes_own_genre": False,
        }
        assert await _mapped_genre_ids(mass, "track", int(leaving.item_id)) == {int(genre.item_id)}
        unchanged = await genre_ctrl.get_library_item(genre.item_id)
        assert "PrAlias" in (unchanged.genre_aliases or [])

    async def test_unowned_tag_becomes_own_genre(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """A carried tag no other genre owns is reported as becoming a genre of its own."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("PrLone"))
        await genre_ctrl.add_alias(genre.item_id, "PrLoneAlias")
        await genre_ctrl.add_alias(genre.item_id, "PrLoneUnused")
        track = await _add_test_track(mass, "PrLone Track")
        await _set_track_genres(mass, int(track.item_id), ["PrLoneAlias"])

        carried = await genre_ctrl.preview_remove_alias(genre.item_id, "PrLoneAlias")
        unused = await genre_ctrl.preview_remove_alias(genre.item_id, "PrLoneUnused")

        assert carried.resolves_to_after == []
        assert carried.becomes_own_genre
        assert not unused.becomes_own_genre

    async def test_counts_only_library_items(
        self, mass: MusicAssistant, genre_ctrl: GenreController
    ) -> None:
        """Items outside the library are not counted, but lose the genre all the same."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("PrlGenre"))
        await genre_ctrl.add_alias(genre.item_id, "PrlAlias")
        leaving = await _add_test_album(mass, "Prl Leaving")
        staying = await _add_test_album(mass, "Prl Staying")
        await _set_album_genres(mass, int(leaving.item_id), ["PrlAlias"])
        await _set_album_genres(mass, int(staying.item_id), ["PrlAlias", "PrlGenre"])
        for album in (leaving, staying):
            await genre_ctrl.add_media_mapping(
                genre.item_id, MediaType.ALBUM, album.item_id, "PrlAlias"
            )
            await _remove_from_library(mass, "album", int(album.item_id))

        preview = await genre_ctrl.preview_remove_alias(genre.item_id, "PrlAlias")
        await genre_ctrl.remove_alias(genre.item_id, "PrlAlias")

        assert preview.leaving.album == preview.staying.album == 0
        assert await _mapped_genre_ids(mass, "album", int(leaving.item_id)) == set()
        assert await _mapped_genre_ids(mass, "album", int(staying.item_id)) == {int(genre.item_id)}

    async def test_self_alias_raises(self, genre_ctrl: GenreController) -> None:
        """Previewing the removal of a genre's own name raises like the command does."""
        genre = await genre_ctrl.add_item_to_library(_make_genre("PrSelf"))
        with pytest.raises(ValueError, match="Cannot remove self-alias"):
            await genre_ctrl.preview_remove_alias(genre.item_id, "PrSelf")
