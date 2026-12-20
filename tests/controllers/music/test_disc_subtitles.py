"""Album-scoped disc subtitles in library track listings."""

from music_assistant_models.media_items import Album, Artist, ProviderMapping, Track, UniqueList

from music_assistant.mass import MusicAssistant


def _mapping(item: str, provider: str = "local_a") -> ProviderMapping:
    return ProviderMapping(
        item_id=item,
        provider_domain="filesystem_local",
        provider_instance=provider,
        in_library=True,
    )


async def _seed(mass: MusicAssistant) -> tuple[Album, list[Track]]:
    artist = await mass.music.artists.add_item_to_library(
        Artist(
            item_id="artist",
            provider="local_a",
            name="Artist",
            provider_mappings={_mapping("artist")},
        )
    )
    album = await mass.music.albums.add_item_to_library(
        Album(
            item_id="album",
            provider="local_a",
            name="Box set",
            artists=UniqueList([artist]),
            provider_mappings={_mapping("album")},
        )
    )
    tracks = []
    for number, subtitle in ((1, "Prélude"), (2, "Finale")):
        tracks.append(
            await mass.music.tracks.add_item_to_library(
                Track(
                    item_id=f"track_{number}",
                    provider="local_a",
                    name=f"Track {number}",
                    artists=UniqueList([artist]),
                    album=album,
                    disc_number=number,
                    track_number=1,
                    disc_subtitle=subtitle,
                    provider_mappings={_mapping(f"track_{number}")},
                )
            )
        )
    return album, tracks


async def test_disc_subtitle_survives_full_and_summary_reads(music_mass: MusicAssistant) -> None:
    """Both listing shapes carry the label from the preferred album relationship."""
    album, tracks = await _seed(music_mass)
    for summary in (False, True):
        listed = await music_mass.music.tracks.get_library_items_by_query(
            summary=summary, extra_query_params={"preferred_album_id": int(album.item_id)}
        )
        assert {t.disc_subtitle for t in listed} == {"Prélude", "Finale"}
    second_album = await music_mass.music.albums.add_item_to_library(
        Album(
            item_id="another",
            provider="local_a",
            name="Another box set",
            artists=tracks[0].artists,
            provider_mappings={_mapping("another")},
        )
    )
    await music_mass.music.tracks._set_track_album(
        int(tracks[0].item_id), second_album, 3, 1, disc_subtitle="Bonus"
    )
    original = await music_mass.music.albums.get_library_album_tracks(album.item_id)
    other = await music_mass.music.albums.get_library_album_tracks(second_album.item_id)
    assert next(t for t in original if t.item_id == tracks[0].item_id).disc_subtitle == "Prélude"
    assert other[0].disc_subtitle == "Bonus"


async def test_overwrite_clears_removed_disc_tag(music_mass: MusicAssistant) -> None:
    """Removing a local tag must not retain its old label."""
    album, tracks = await _seed(music_mass)
    tracks[0].disc_subtitle = None
    await music_mass.music.tracks.update_item_in_library(
        tracks[0].item_id, tracks[0], overwrite=True
    )
    current = await music_mass.music.albums.get_library_album_tracks(album.item_id)
    assert next(t for t in current if t.item_id == tracks[0].item_id).disc_subtitle is None


async def test_missing_provider_label_preserves_only_the_same_album_link(
    music_mass: MusicAssistant,
) -> None:
    """An unlabeled provider update retains that album's label, not another album's."""
    album, tracks = await _seed(music_mass)
    await music_mass.music.tracks._set_track_album(int(tracks[0].item_id), album, 1, 1)
    current = await music_mass.music.albums.get_library_album_tracks(album.item_id)
    assert next(t for t in current if t.item_id == tracks[0].item_id).disc_subtitle == "Prélude"
    other = await music_mass.music.albums.add_item_to_library(
        Album(
            item_id="other",
            provider="local_a",
            name="Other album",
            artists=tracks[0].artists,
            provider_mappings={_mapping("other")},
        )
    )
    await music_mass.music.tracks._set_track_album(int(tracks[0].item_id), other, 1, 1)
    assert (await music_mass.music.albums.get_library_album_tracks(other.item_id))[
        0
    ].disc_subtitle is None
