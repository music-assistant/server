"""Tests for the iHeartRadio parsers."""

from __future__ import annotations

from unittest.mock import patch

from music_assistant_models.enums import ImageType, MediaType

from music_assistant.providers.iheartradio.parsers import (
    parse_album,
    parse_live_station,
    parse_now_playing,
    parse_playlist,
    parse_podcast,
    parse_podcast_episode,
    parse_track,
    pick_stream_url,
    playlist_item_id,
    split_playlist_item_id,
)

from .conftest import (
    COLLECTION,
    DOMAIN,
    EPISODE,
    INSTANCE_ID,
    NOW_PLAYING,
    PODCAST,
    PROFILE_ID,
    STATION,
)


def test_parse_live_station() -> None:
    """A station payload becomes a Radio with artwork, genres and its website."""
    radio = parse_live_station(STATION, INSTANCE_ID, DOMAIN)
    assert radio is not None
    assert radio.item_id == "6185"
    assert radio.name == "KIIS 1065"
    assert radio.metadata.description == "Sydney's #1 Hit Music Station"
    assert radio.metadata.genres == {"Pop"}
    assert {image.type for image in radio.metadata.images or []} == {
        ImageType.THUMB,
        ImageType.LOGO,
    }
    assert next(iter(radio.provider_mappings)).url == "https://kiis1065.com.au"


def test_parse_live_station_from_search_hit() -> None:
    """A search hit names its artwork and genre differently from the station endpoints."""
    hit = {
        "id": 6185,
        "name": "KIIS 1065",
        "imageUrl": "https://i.iheart.com/x.png",
        "genre": "Pop",
    }
    radio = parse_live_station(hit, INSTANCE_ID, DOMAIN)
    assert radio is not None
    assert radio.image is not None
    assert radio.image.path == "https://i.iheart.com/x.png"
    assert radio.metadata.genres == {"Pop"}


def test_parse_podcast_from_search_hit() -> None:
    """A search hit calls the artwork image where the podcast endpoints call it imageUrl."""
    podcast = parse_podcast(
        {**PODCAST, "imageUrl": None, "image": "https://x/y.jpg"}, INSTANCE_ID, DOMAIN
    )
    assert podcast is not None
    assert podcast.image is not None
    assert podcast.image.path == "https://x/y.jpg"
    assert podcast.metadata.genres == {"Spoken Word"}


def test_parse_podcast_episode() -> None:
    """An episode carries its podcast, publication date and the podcast's artwork."""
    episode = parse_podcast_episode(EPISODE, "21124503", 3, INSTANCE_ID, DOMAIN, PODCAST)
    assert episode is not None
    assert episode.item_id == "21124503:343681362"
    assert episode.position == 3
    assert episode.duration == 1862
    assert episode.podcast.media_type == MediaType.PODCAST
    assert episode.podcast.name == PODCAST["title"]
    assert episode.metadata.release_date is not None
    assert episode.metadata.release_date.year == 2026
    assert episode.metadata.explicit is False
    assert episode.image is not None
    assert episode.image.path == PODCAST["imageUrl"]


def test_parse_now_playing() -> None:
    """The now-playing payload gives title, artist, album, artwork and duration."""
    metadata = parse_now_playing(NOW_PLAYING, "https://station.png")
    assert metadata is not None
    assert metadata.title == "Red Rocks"
    assert metadata.artist == "Above & Beyond"
    assert metadata.album == "The Club Instrumentals"
    assert metadata.image_url == "https://image.iheart.com/red-rocks.jpg"
    assert metadata.duration == 466
    assert metadata.elapsed_time == 466
    assert parse_now_playing({}, None) is None


def test_parse_now_playing_progress_keeps_its_fraction() -> None:
    """The progress since the track started keeps its fraction of a second."""
    with patch("music_assistant.providers.iheartradio.parsers.time") as mock_time:
        # startTime is 1789223779063 ms
        mock_time.time.return_value = 1789223779 + 30.5
        metadata = parse_now_playing(NOW_PLAYING, None)
    assert metadata is not None
    assert metadata.elapsed_time == 30.5


def test_pick_stream_url() -> None:
    """The secure HLS stream wins, then the secure Shoutcast one."""
    assert pick_stream_url(STATION["streams"]) == "https://example.com/kiis.m3u8"
    streams = {"shoutcast_stream": "http://x.aac", "secure_shoutcast_stream": "https://x.aac"}
    assert pick_stream_url(streams) == "https://x.aac"
    assert pick_stream_url({}) is None


def test_only_an_explicit_label_is_kept() -> None:
    """A false label from iHeartRadio is left unknown, as it sends false for anything unlabelled."""
    album = {"albumId": 69539880, "title": "Brothers in Arms", "artistId": 98550}
    track = {"id": 69539882, "title": "Money for Nothing", "artistId": 98550, "duration": 506}
    labels = {}
    for explicit in (False, True):
        parsed_album = parse_album({**album, "explicitLyrics": explicit}, INSTANCE_ID, DOMAIN)
        parsed_track = parse_track({**track, "explicitLyrics": explicit}, INSTANCE_ID, DOMAIN)
        assert parsed_album is not None
        assert parsed_track is not None
        labels[explicit] = (parsed_album.metadata.explicit, parsed_track.metadata.explicit)

    assert labels == {False: (None, None), True: (True, True)}


def test_a_version_in_a_title_is_split_off() -> None:
    """A version iHeartRadio writes inside a title is kept apart, as other services do."""
    track = parse_track(
        {
            "id": 330451535,
            "title": "Have You Ever Seen The Rain (John's Version)",
            "albumId": 330451533,
            "albumName": "Up Around The Bend (John\u2019s Version)",
        },
        INSTANCE_ID,
        DOMAIN,
    )
    featured = parse_track(
        {
            "id": 1063523,
            "title": "Stop Draggin' My Heart Around (with Tom Petty and The Heartbreakers)",
        },
        INSTANCE_ID,
        DOMAIN,
    )
    labelled = parse_track(
        {"id": 48026875, "title": "Night Moves", "version": "Remastered 2011"}, INSTANCE_ID, DOMAIN
    )
    album = parse_album(
        {"albumId": 330451533, "title": "Up Around The Bend (John\u2019s Version)"},
        INSTANCE_ID,
        DOMAIN,
    )
    assert track is not None
    assert track.album is not None
    assert featured is not None
    assert labelled is not None
    assert album is not None

    assert (track.name, track.version) == ("Have You Ever Seen The Rain", "John's Version")
    assert (track.album.name, track.album.version) == ("Up Around The Bend", "John\u2019s Version")
    assert (featured.name, featured.version) == ("Stop Draggin' My Heart Around", "")
    assert (labelled.name, labelled.version) == ("Night Moves", "Remastered 2011")
    assert (album.name, album.version) == ("Up Around The Bend", "John\u2019s Version")


def test_parse_playlist() -> None:
    """A collection becomes a read-only Playlist keyed by its owner and its own id."""
    playlist = parse_playlist(COLLECTION, INSTANCE_ID, DOMAIN)
    assert playlist is not None
    assert playlist.item_id == f"{PROFILE_ID}:{COLLECTION['id']}"
    assert playlist.name == "Weekly Mixtape"
    assert playlist.owner == "iHeartRadio"
    assert playlist.is_editable is False
    assert playlist.metadata.description == "New music picked for you every week."
    assert playlist.image is not None
    assert playlist.image.path == "https://i.iheart.com/v3/url/mixtape.jpg"
    assert [mapping.item_id for mapping in playlist.provider_mappings] == [playlist.item_id]


def test_parse_playlist_needs_an_owner_and_an_id() -> None:
    """A collection without its owner or its own id is no playlist."""
    assert parse_playlist({**COLLECTION, "userId": None}, INSTANCE_ID, DOMAIN) is None
    assert parse_playlist({**COLLECTION, "id": ""}, INSTANCE_ID, DOMAIN) is None


def test_playlist_item_id_round_trip() -> None:
    """A playlist item id splits back into its owner and its own id."""
    item_id = playlist_item_id(PROFILE_ID, "abc123")
    assert item_id == f"{PROFILE_ID}:abc123"
    assert split_playlist_item_id(item_id) == (PROFILE_ID, "abc123")
    assert split_playlist_item_id("abc123") is None
    assert split_playlist_item_id(":abc123") is None
    assert split_playlist_item_id(f"{PROFILE_ID}:") is None
