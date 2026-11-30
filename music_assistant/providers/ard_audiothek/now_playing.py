"""What plays on an ARD Sounds radio station, from the public program service of the ARD."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

import aiohttp
from music_assistant_models.streamdetails import StreamMetadata

# The service behind the player on ardsounds.de, it takes the core ids of the livestreams.
NOW_PLAYING_URL: Final[str] = "https://programm-api.ard.de/radio/api/now"
NOW_PLAYING_TIMEOUT: Final[aiohttp.ClientTimeout] = aiohttp.ClientTimeout(total=10)
# Several players on the same station share one answer.
NOW_PLAYING_CACHE_SECONDS: Final[int] = 10
NOW_PLAYING_RATE_LIMIT: Final[int] = 2
NOW_PLAYING_RATE_PERIOD: Final[float] = 1.0

# The HLS live edge of the ARD and the buffer of the player. The live edge was measured
# at about 4 seconds behind the studio, BBC Sounds measured the same sum at about 7 seconds.
LIVE_EDGE_LATENCY: Final[int] = 7

# Ask again shortly after something changes, but never more often than this.
MIN_UPDATE_INTERVAL: Final[int] = 5
# A song or a program can end earlier than announced, so ask again after this at the latest.
MAX_UPDATE_INTERVAL: Final[int] = 60
UPDATE_AFTER_CHANGE_SECONDS: Final[int] = 2
# Between two songs the next one can start any moment; asking this often still shows it
# before the listener, who is behind the studio, hears it.
BETWEEN_SONGS_INTERVAL: Final[int] = 15
# After a failed request, unless the service says how long to wait.
FAILED_UPDATE_INTERVAL: Final[int] = MAX_UPDATE_INTERVAL
# Items that ended this long before what the listener hears are forgotten.
HISTORY_SECONDS: Final[int] = 300
IMAGE_WIDTH: Final[int] = 600

# The service shows a generic note picture for songs it has no cover for.
_DEFAULT_COVER_PATH: Final[str] = "/radioimages/cover_defaults/"
_MUSIC_CLIP_TYPE: Final[str] = "music"


@dataclass(frozen=True)
class OnAirItem:
    """A song or a program of a station, timed by the studio."""

    # identifies the item, so a change of it can be told apart from a repeat
    key: str
    is_song: bool
    has_cover: bool
    title: str
    artist: str | None
    image_url: str | None
    description: str | None
    start: datetime | None
    end: datetime | None

    def covers(self, at: datetime) -> bool:
        """
        Return whether the item is on air at a time.

        :param at: The time, with a time zone.
        """
        return (self.start is None or self.start <= at) and (self.end is None or at < self.end)

    def metadata(self, at: datetime, now: datetime) -> StreamMetadata:
        """
        Return the metadata to show for the item when the listener hears a time.

        :param at: The time the listener hears, with a time zone.
        :param now: The current time, which the elapsed time counts on from.
        """
        duration = None
        if self.is_song and self.start and self.end and self.end > self.start:
            duration = int((self.end - self.start).total_seconds())
        elapsed = (
            max(0, int((at - self.start).total_seconds())) if duration and self.start else None
        )
        return StreamMetadata(
            title=self.title,
            artist=self.artist,
            image_url=self.image_url,
            description=self.description,
            duration=duration,
            elapsed_time=elapsed,
            elapsed_time_last_updated=now.timestamp() if elapsed is not None else None,
        )


@dataclass
class OnAirHistory:
    """The songs and programs a station announced, kept until the listener has heard them."""

    items: dict[str, OnAirItem] = field(default_factory=dict)

    def add(self, items: list[OnAirItem], heard_at: datetime) -> None:
        """
        Remember announced items and forget the ones the listener heard long ago.

        :param items: The items the service announced now.
        :param heard_at: The time the listener hears, with a time zone.
        """
        for item in items:
            self.items[item.key] = item
        forget_before = heard_at - timedelta(seconds=HISTORY_SECONDS)
        self.items = {
            key: item
            for key, item in self.items.items()
            if item.end is None or item.end >= forget_before
        }

    def clear(self) -> None:
        """Forget all items, when the service knows nothing about the station."""
        self.items.clear()

    def on_air(self, heard_at: datetime) -> OnAirItem | None:
        """
        Return the item the listener hears: a song over a program, the latest one first.

        :param heard_at: The time the listener hears, with a time zone.
        """
        candidates = [item for item in self.items.values() if item.covers(heard_at)]
        if not candidates:
            return None
        return max(candidates, key=lambda item: (item.is_song, _timestamp(item.start)))

    def next_update_interval(self, now: datetime, heard_at: datetime) -> int:
        """
        Return the number of seconds until the station should be asked again.

        That is when the studio moves on, so the next item is known in time, or when the
        listener reaches the next start or end of an item. Between two songs of a station
        that plays music, the next song is asked for often.

        :param now: The current time, with a time zone.
        :param heard_at: The time the listener hears, with a time zone.
        """
        waits: list[float] = []
        songs = [item for item in self.items.values() if item.is_song]
        if songs and not any(song.covers(now) for song in songs):
            waits.append(BETWEEN_SONGS_INTERVAL - UPDATE_AFTER_CHANGE_SECONDS)
        for item in self.items.values():
            if item.end is not None and item.end > now:
                waits.append((item.end - now).total_seconds())
            for change in (item.start, item.end):
                if change is not None and change > heard_at:
                    waits.append((change - heard_at).total_seconds())
        if not waits:
            return MAX_UPDATE_INTERVAL
        seconds = int(min(waits)) + UPDATE_AFTER_CHANGE_SECONDS
        return max(MIN_UPDATE_INTERVAL, min(MAX_UPDATE_INTERVAL, seconds))


def find_station_entry(answer: Any, livestream_id: str) -> dict[str, Any] | None:
    """
    Return the entry for one livestream from an answer of the service.

    :param answer: The JSON answer of the service.
    :param livestream_id: The core id of the livestream.
    """
    if not isinstance(answer, list):
        return None
    for entry in answer:
        if isinstance(entry, dict) and entry.get("livestreamId") == livestream_id:
            return entry
    return None


def parse_on_air_items(entry: dict[str, Any] | None) -> list[OnAirItem]:
    """
    Return the program and the song a station has on air, as far as the service knows them.

    :param entry: The entry of the station in the answer of the service.
    """
    if not entry:
        return []
    items: list[OnAirItem] = []
    program_image = _first_image_url(entry.get("images"))
    if program_title := _text(entry.get("title")):
        items.append(
            OnAirItem(
                key=f"program|{entry.get('start')}|{program_title}",
                is_song=False,
                has_cover=program_image is not None,
                title=program_title,
                artist=None,
                image_url=program_image,
                description=_text(entry.get("subTitle")),
                start=_parse_time(entry.get("start")),
                end=_parse_time(entry.get("end")),
            )
        )
    clip = entry.get("clip")
    # spoken clips (presenter, news, traffic) show the program instead
    if isinstance(clip, dict) and clip.get("type") == _MUSIC_CLIP_TYPE:
        if song := _parse_song(clip, program_image):
            items.append(song)
    return items


def _parse_song(clip: dict[str, Any], program_image: str | None) -> OnAirItem | None:
    """Return the song of a music clip, or None when it has no title, start or end."""
    title = _text(clip.get("title"))
    start = _parse_time(clip.get("start"))
    # without an end, a song would stay on display through the talk after it
    end = _parse_time(clip.get("end"))
    if not title or start is None or end is None:
        return None
    cover = _image_url(clip.get("image"))
    if cover is not None and _DEFAULT_COVER_PATH in cover:
        cover = None
    return OnAirItem(
        key=f"song|{clip.get('start')}|{title}",
        is_song=True,
        has_cover=cover is not None,
        title=title,
        artist=_text(clip.get("artist")),
        # without a cover the program picture shows while a cover is looked up
        image_url=cover or program_image,
        description=None,
        start=start,
        end=end,
    )


def _timestamp(value: datetime | None) -> float:
    """Return a time as a number to sort by, a missing time first."""
    return value.timestamp() if value is not None else float("-inf")


def _first_image_url(images: Any) -> str | None:
    """Return the url of the first usable image in a list of images."""
    if not isinstance(images, list):
        return None
    for image in images:
        if url := _image_url(image):
            return url
    return None


def _image_url(image: Any) -> str | None:
    """Return the url of an image with the width filled in."""
    if not isinstance(image, dict):
        return None
    url = image.get("url")
    if not isinstance(url, str) or not url.startswith("http"):
        return None
    return url.replace("{width}", str(IMAGE_WIDTH))


def _parse_time(value: Any) -> datetime | None:
    """Return a time of the service, or None when it is missing or unreadable."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _text(value: Any) -> str | None:
    """Return a text without surrounding white space, or None when it is empty."""
    if not isinstance(value, str):
        return None
    return value.strip() or None
