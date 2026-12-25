"""ListenBrainz metadata provider: the most listened tracks of an artist."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import aiohttp
from music_assistant_models.enums import ExternalID, ImageType, MediaType, ProviderFeature
from music_assistant_models.errors import InvalidToken, LoginFailed, SetupFailedError
from music_assistant_models.media_items import ItemMapping, MediaItemImage, Track, UniqueList

from music_assistant.constants import EXTERNAL_ID_PROVIDER
from music_assistant.helpers.compare import match_ranked_tracks
from music_assistant.helpers.external_ids import external_item_id, normalize_external_id
from music_assistant.models.metadata_provider import MetadataProvider
from music_assistant.providers.listenbrainz.client import TOP_TRACKS_LIMIT, ListenBrainzClient

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from music_assistant_models.media_items import Artist

    from music_assistant.providers.listenbrainz.client import TopRecording

CONF_USER_TOKEN = "user_token"  # noqa: S105 - config key
SUPPORTED_FEATURES: set[ProviderFeature] = {ProviderFeature.ARTIST_TOPTRACKS}


class ListenBrainzProvider(MetadataProvider):
    """Metadata provider for the popularity data of ListenBrainz."""

    _client: ListenBrainzClient

    async def handle_async_init(self) -> None:
        """Check the configured user token, which ListenBrainz asks for with every request."""
        self._client = ListenBrainzClient(self.mass, str(self.get_setup_value(CONF_USER_TOKEN)))
        try:
            valid = await self._client.validate_token()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SetupFailedError(
                f"Unable to connect to ListenBrainz: {str(err) or type(err).__name__}",
                translation_key="connection_failed",
                translation_owner=self.translation_owner,
            ) from err
        if not valid:
            raise InvalidToken(
                "Invalid ListenBrainz user token",
                translation_key="token_invalid",
                translation_owner=self.translation_owner,
            )

    async def get_artist_toptracks(
        self, artist: Artist, limit: int = TOP_TRACKS_LIMIT
    ) -> list[Track]:
        """
        Return the recordings of an artist that are listened to most on ListenBrainz, as tracks.

        A recording the user has in the library is listed as that library track, and one found
        on a music provider before as the track stored then, while a copy of it is available.
        Any other is listed as a track known only by its recording id, which is looked up when
        it is opened or played, but only when one of the user's music providers can be asked
        for it. Empty for an artist that is not a library item or has no MusicBrainz id, or one
        ListenBrainz has no list for.

        :param artist: The reference artist.
        :param limit: Maximum number of top tracks to return.
        """
        if artist.provider != "library" or not artist.mbid:
            return []
        try:
            top = await self._client.get_top_recordings(artist.mbid)
        except LoginFailed as err:
            # a rejected token stays rejected, so ask the user for another one
            self.unload_with_error(err)
            raise
        if not top.recordings:
            return []
        artist_mbid = normalize_external_id(ExternalID.MB_ARTIST, artist.mbid)
        credited = await self.mass.music.artists.get_library_items_by_external_id_batch(
            ExternalID.MB_ARTIST,
            {mbid for recording in top.recordings for mbid in recording.artist_mbids}
            - {artist_mbid},
        )
        artist_mapping = ItemMapping.from_item(artist)
        external_tracks = {
            recording.recording_mbid: _external_top_track(recording, artist_mapping, credited)
            for recording in top.recordings
        }
        if top.fetched:
            # kept for a client that plays one by its uri alone; what it is listed as only
            # changes with the answer, which is fetched anew once a week
            await asyncio.gather(
                *(
                    self.mass.music.tracks.store_listed_external_item(track)
                    for track in external_tracks.values()
                )
            )
        found_tracks = await self._library_tracks_of_recordings(artist, top.recordings)
        # a track found on a music provider before is stored outside the library under its
        # recording id; once its copies are gone, the recording is listed (and looked up) as
        # an external track again
        found_tracks.update(
            await self.mass.music.tracks.get_library_items_by_external_id_batch(
                ExternalID.MB_RECORDING,
                [
                    recording.recording_mbid
                    for recording in top.recordings
                    if recording.recording_mbid not in found_tracks
                ],
                in_library_or_available=True,
            )
        )
        if self.mass.music.tracks.can_look_up_recordings():
            tracks = [
                found_tracks.get(recording_mbid) or external_track
                for recording_mbid, external_track in external_tracks.items()
            ]
        else:
            # a track the user does not have could never be found for them
            tracks = [
                found_tracks[recording_mbid]
                for recording_mbid in external_tracks
                if recording_mbid in found_tracks
            ]
        return tracks[:limit]

    async def _library_tracks_of_recordings(
        self, artist: Artist, recordings: Sequence[TopRecording]
    ) -> dict[str, Track]:
        """
        Return the library tracks on the user's sources that are the given recordings.

        A recording is found by its MusicBrainz id, else by its title among the library tracks
        of the artist.

        :param artist: The in-library artist the recordings are ranked for.
        :param recordings: The recordings to find.
        :returns: The tracks by recording id, for the recordings that were found.
        """
        found = await self.mass.music.tracks.get_library_items_by_external_id_batch(
            ExternalID.MB_RECORDING,
            {recording.recording_mbid for recording in recordings},
            in_library_only=True,
        )
        unmatched = [recording for recording in recordings if recording.recording_mbid not in found]
        if not unmatched:
            return found
        matched_ids = {track.item_id for track in found.values()}
        artist_tracks = [
            track
            for track in await self.mass.music.artists.get_library_artist_tracks(artist.item_id)
            if track.item_id not in matched_ids
        ]
        # comparing every title with every track takes too long for the event loop once an
        # artist has many tracks
        by_title = await asyncio.to_thread(
            lambda: list(
                match_ranked_tracks(
                    ((recording.name, recording.recording_mbid) for recording in unmatched),
                    artist_tracks,
                )
            )
        )
        found.update(
            (recording.recording_mbid, track)
            for recording, track in zip(unmatched, by_title, strict=True)
            if track
        )
        return found


def _external_top_track(
    recording: TopRecording, artist: ItemMapping, credited: Mapping[str, Artist]
) -> Track:
    """
    Return a recording ListenBrainz ranks as a track known only by its recording id.

    :param recording: The recording, as ranked.
    :param artist: The library artist the recording is ranked for.
    :param credited: The other library artists, by MusicBrainz id; the ones credited for the
        recording are named after the artist.
    """
    track = Track(
        item_id=external_item_id(ExternalID.MB_RECORDING, recording.recording_mbid),
        provider=EXTERNAL_ID_PROVIDER,
        name=recording.name,
        duration=recording.duration or 0,
        artists=UniqueList(
            [
                artist,
                *(
                    ItemMapping.from_item(credited[mbid])
                    for mbid in recording.artist_mbids
                    if mbid in credited
                ),
            ]
        ),
        external_ids={(ExternalID.MB_RECORDING, recording.recording_mbid)},
        provider_mappings=set(),
    )
    if recording.release_mbid and recording.release_name:
        # the release is looked up when it is opened
        track.album = ItemMapping(
            media_type=MediaType.ALBUM,
            item_id=external_item_id(ExternalID.MB_ALBUM, recording.release_mbid),
            provider=EXTERNAL_ID_PROVIDER,
            name=recording.release_name,
        )
    if recording.cover_url:
        track.metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=recording.cover_url,
                provider="coverartarchive",
                remotely_accessible=True,
            )
        )
    return track
