"""Test parsing SiriusXM models into Music Assistant models."""

from __future__ import annotations

from aiosxm import Image, NowPlaying
from music_assistant_models.enums import ImageType

from music_assistant.providers.siriusxm.parsers import (
    THUMB_SIZE,
    parse_radio,
    parse_stream_metadata,
    parse_track,
    parse_xtra_playlist,
)

from .conftest import make_channel, make_track

INSTANCE_ID = "siriusxm--test123"
DOMAIN = "siriusxm"


def test_parse_radio() -> None:
    """A channel becomes a Radio item with artwork and metadata."""
    radio = parse_radio(make_channel(), INSTANCE_ID, DOMAIN)

    assert radio.item_id == make_channel().id
    assert radio.name == "SiriusXM Hits 1"
    assert radio.provider == INSTANCE_ID
    assert radio.metadata.description == "Today's hits"
    assert radio.metadata.genres == {"Pop"}

    mapping = next(iter(radio.provider_mappings))
    assert mapping.provider_domain == DOMAIN
    assert mapping.provider_instance == INSTANCE_ID
    assert mapping.available is True

    image_types = {image.type for image in radio.metadata.images or []}
    assert image_types == {
        ImageType.THUMB,
        ImageType.LOGO,
        ImageType.BANNER,
        ImageType.LANDSCAPE,
    }
    # SiriusXM's image service is https-only, so no upgrade step is needed.
    assert all((image.path or "").startswith("https://") for image in radio.metadata.images or [])


def test_parse_radio_uses_dark_logo_for_logo() -> None:
    """Logo uses the transparent dark_logo when SiriusXM provides one."""
    channel = make_channel()
    channel.images.append(Image(name="dark_logo", aspect_ratio="1x1", key="dark-logo-key"))
    radio = parse_radio(channel, INSTANCE_ID, DOMAIN)

    by_type = {image.type: image for image in radio.metadata.images or []}
    assert by_type[ImageType.THUMB].path == channel.image_url("tile", "1x1", THUMB_SIZE)
    assert by_type[ImageType.LOGO].path == channel.image_url("dark_logo", "1x1", THUMB_SIZE)
    assert by_type[ImageType.THUMB].path != by_type[ImageType.LOGO].path


def test_parse_radio_falls_back_when_tile_is_missing() -> None:
    """Thumb and logo fall back when the preferred image kind is absent."""
    channel = make_channel()
    channel.images = [
        Image(name="dark_logo", aspect_ratio="1x1", key="dark-logo-key"),
        Image(name="background", aspect_ratio="16x9", key="bg-key"),
    ]
    radio = parse_radio(channel, INSTANCE_ID, DOMAIN)

    by_type = {image.type: image for image in radio.metadata.images or []}
    expected = channel.image_url("dark_logo", "1x1", THUMB_SIZE)
    assert by_type[ImageType.THUMB].path == expected
    assert by_type[ImageType.LOGO].path == expected


def test_parse_xtra_playlist_uses_dark_logo_for_logo() -> None:
    """Xtra channels use the same thumb/logo split as linear radio."""
    channel = make_channel(channel_type="channel-xtra")
    channel.images.append(Image(name="dark_logo", aspect_ratio="1x1", key="dark-logo-key"))
    playlist = parse_xtra_playlist(channel, INSTANCE_ID, DOMAIN)

    by_type = {image.type: image for image in playlist.metadata.images or []}
    assert by_type[ImageType.THUMB].path == channel.image_url("tile", "1x1", THUMB_SIZE)
    assert by_type[ImageType.LOGO].path == channel.image_url("dark_logo", "1x1", THUMB_SIZE)


def test_parse_track() -> None:
    """A queued track keeps its own artwork and carries no album."""
    track = parse_track(make_track(), "artist-station", "s1", INSTANCE_ID, DOMAIN)

    assert track.name == "Volare"
    assert [artist.name for artist in track.artists] == ["Dean Martin"]
    assert track.album is None

    image_types = {image.type for image in track.metadata.images or []}
    assert image_types == {ImageType.THUMB, ImageType.LOGO}


def test_parse_radio_unavailable_when_off_air() -> None:
    """An off-air or unentitled channel is mapped as unavailable."""
    off_air = parse_radio(make_channel(off_air=True), INSTANCE_ID, DOMAIN)
    assert next(iter(off_air.provider_mappings)).available is False

    unentitled = parse_radio(make_channel(unentitled=True), INSTANCE_ID, DOMAIN)
    assert next(iter(unentitled.provider_mappings)).available is False


def test_parse_stream_metadata() -> None:
    """Now-playing data becomes StreamMetadata with the show as the album."""
    metadata = parse_stream_metadata(
        NowPlaying(
            channel_id="1",
            title="Le Freak",
            artist="Chic",
            show="70s Hits",
            image_key="art-key",
        )
    )

    assert metadata is not None
    assert metadata.title == "Le Freak"
    assert metadata.artist == "Chic"
    assert metadata.album == "70s Hits"
    assert metadata.image_url is not None


def test_parse_stream_metadata_falls_back_to_channel_art() -> None:
    """A track without artwork falls back to the channel logo."""
    metadata = parse_stream_metadata(
        NowPlaying(channel_id="1", title="Le Freak", artist="Chic"),
        fallback_image="https://example.com/logo.png",
    )

    assert metadata is not None
    assert metadata.image_url == "https://example.com/logo.png"


def test_parse_stream_metadata_skips_ads() -> None:
    """Ad breaks produce no metadata, so the station name stays on screen."""
    assert (
        parse_stream_metadata(
            NowPlaying(channel_id="1", title="Some Advert", artist="Brand", is_ad=True)
        )
        is None
    )


def test_parse_stream_metadata_requires_title() -> None:
    """An entry without a title yields nothing."""
    assert parse_stream_metadata(NowPlaying(channel_id="1")) is None
