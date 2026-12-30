"""Shared SQL fragments for completed-play statistics."""

from music_assistant_models.enums import MediaType

from music_assistant.constants import (
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_ALBUMS,
    DB_TABLE_PLAY_HISTORY,
    DB_TABLE_PROVIDER_MAPPINGS,
    DB_TABLE_STATISTICS_HIDDEN_TRACKS,
)

# Correlated NOT EXISTS that excludes plays of a track the playing user has hidden.
# References play_history columns by their table name so the inner provider_mappings
# join does not shadow them. Usable in any WHERE clause whose outer FROM is play_history.
PLAY_HISTORY_HIDDEN_FILTER = f"""
    NOT EXISTS (
        SELECT 1 FROM {DB_TABLE_STATISTICS_HIDDEN_TRACKS} h
        WHERE h.user_id = {DB_TABLE_PLAY_HISTORY}.userid
            AND h.media_type = {DB_TABLE_PLAY_HISTORY}.media_type
            AND (
                (
                    h.provider = {DB_TABLE_PLAY_HISTORY}.provider
                    AND h.item_id = {DB_TABLE_PLAY_HISTORY}.item_id
                )
                OR (
                    h.provider = 'library'
                    AND EXISTS (
                        SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} hidden_pm
                        WHERE hidden_pm.media_type = {DB_TABLE_PLAY_HISTORY}.media_type
                            AND (
                                hidden_pm.provider_instance = {DB_TABLE_PLAY_HISTORY}.provider
                                OR hidden_pm.provider_domain = {DB_TABLE_PLAY_HISTORY}.provider
                            )
                            AND hidden_pm.provider_item_id = {DB_TABLE_PLAY_HISTORY}.item_id
                            AND hidden_pm.item_id = CAST(h.item_id AS INTEGER)
                    )
                )
                OR (
                    h.provider != 'library'
                    AND EXISTS (
                        SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} hidden_pm
                        WHERE hidden_pm.media_type = {DB_TABLE_PLAY_HISTORY}.media_type
                            AND (
                                hidden_pm.provider_instance = h.provider
                                OR hidden_pm.provider_domain = h.provider
                            )
                            AND hidden_pm.provider_item_id = h.item_id
                            AND (
                                (
                                    {DB_TABLE_PLAY_HISTORY}.provider = 'library'
                                    AND hidden_pm.item_id = CAST({DB_TABLE_PLAY_HISTORY}.item_id AS INTEGER)
                                )
                                OR EXISTS (
                                    SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} play_pm
                                    WHERE play_pm.media_type = {DB_TABLE_PLAY_HISTORY}.media_type
                                        AND (
                                            play_pm.provider_instance = {DB_TABLE_PLAY_HISTORY}.provider
                                            OR play_pm.provider_domain = {DB_TABLE_PLAY_HISTORY}.provider
                                        )
                                        AND play_pm.provider_item_id = {DB_TABLE_PLAY_HISTORY}.item_id
                                        AND play_pm.item_id = hidden_pm.item_id
                                )
                            )
                    )
                )
            )
    )
"""

PLAY_HISTORY_EVENT_TYPES = (
    MediaType.TRACK.value,
    MediaType.RADIO.value,
    MediaType.AUDIOBOOK.value,
    MediaType.PODCAST_EPISODE.value,
)
PLAY_HISTORY_EVENT_TYPE_SQL = ", ".join(
    f"'{media_type}'" for media_type in PLAY_HISTORY_EVENT_TYPES
)
# Domain-scoped history must resolve to one account mapping, while exact instances win.
# Several accounts can map the same domain ID; choosing one prevents a join from
# multiplying a single play into several events.
PROVIDER_MAPPING_JOIN = f"""
    {{mapping}}.media_type = {{media_type}}
    AND {{mapping}}.provider_item_id = {{item_id}}
    AND {{mapping}}.provider_instance = COALESCE(
        (
            SELECT exact_mapping.provider_instance
            FROM {DB_TABLE_PROVIDER_MAPPINGS} AS exact_mapping
            WHERE exact_mapping.media_type = {{media_type}}
                AND exact_mapping.provider_item_id = {{item_id}}
                AND exact_mapping.provider_instance = {{provider}}
            LIMIT 1
        ),
        (
            SELECT domain_mapping.provider_instance
            FROM {DB_TABLE_PROVIDER_MAPPINGS} AS domain_mapping
            WHERE domain_mapping.media_type = {{media_type}}
                AND domain_mapping.provider_item_id = {{item_id}}
                AND domain_mapping.provider_domain = {{provider}}
            ORDER BY domain_mapping.item_id, domain_mapping.provider_instance
            LIMIT 1
        )
    )
"""
# A played pair counts as its library item when it is one or maps to one, else as the
# played item; use with PLAYED_ITEM_MAPPING_JOIN.
PLAYED_ITEM_KEY_COLUMNS = """
    CASE
        WHEN played_pairs.provider = 'library' THEN played_pairs.item_id
        WHEN provider_mappings.item_id IS NOT NULL
            THEN CAST(provider_mappings.item_id AS TEXT)
        ELSE played_pairs.item_id
    END AS item_id,
    CASE
        WHEN played_pairs.provider = 'library'
            OR provider_mappings.item_id IS NOT NULL THEN 'library'
        ELSE played_pairs.provider
    END AS provider
"""
PLAYED_ITEM_MAPPING_JOIN = f"""
    LEFT JOIN {DB_TABLE_PROVIDER_MAPPINGS} AS provider_mappings
        ON {
    PROVIDER_MAPPING_JOIN.format(
        mapping="provider_mappings",
        media_type="played_pairs.media_type",
        item_id="played_pairs.item_id",
        provider="played_pairs.provider",
    )
}
"""
# Seconds of one play, in a query that joins tracks: the length of the library track, else
# the longest length stored with any play of the item, as not every play has one. None when
# neither is known.
PLAY_SECONDS = "CASE WHEN tracks.duration > 0 THEN tracks.duration ELSE {plays}.duration END"
TRACK_HISTORY_CTE = f"""
    played_pairs AS (
        SELECT
            provider,
            item_id,
            media_type,
            COUNT(*) AS play_count,
            MAX(duration) AS duration
        FROM {DB_TABLE_PLAY_HISTORY}
        WHERE userid IN :user_ids
            AND media_type = :media_type
            AND timestamp >= :cutoff_timestamp
            AND timestamp < :end_timestamp
            AND {PLAY_HISTORY_HIDDEN_FILTER}
        GROUP BY provider, item_id, media_type
    ), history_tracks AS (
        SELECT provider_mappings.item_id AS track_id,
            SUM(played_pairs.play_count) AS play_count
        FROM played_pairs
        INNER JOIN {DB_TABLE_PROVIDER_MAPPINGS} AS provider_mappings
            ON {
    PROVIDER_MAPPING_JOIN.format(
        mapping="provider_mappings",
        media_type="played_pairs.media_type",
        item_id="played_pairs.item_id",
        provider="played_pairs.provider",
    )
}
        WHERE played_pairs.provider != 'library'
        GROUP BY provider_mappings.item_id
        UNION ALL
        SELECT CAST(item_id AS INTEGER) AS track_id, play_count
        FROM played_pairs
        WHERE provider = 'library'
    )
"""
TRACK_ALBUMS_CTE = f"""
    track_albums AS (
        SELECT
            history_tracks.play_count,
            albums.item_id,
            albums.name,
            json_extract(albums.metadata, '$.images[0]') AS image
        FROM history_tracks
        INNER JOIN {DB_TABLE_ALBUM_TRACKS} AS album_tracks
            ON album_tracks.track_id = history_tracks.track_id
        INNER JOIN {DB_TABLE_ALBUMS} AS albums
            ON albums.item_id = album_tracks.album_id
    )
"""
# Selecting an artist is not a listening event; artist statistics come from the
# credits stored on completed track plays, not from artist/container history rows.
# Aliases with different display metadata still represent one artist credit per play.
TRACK_ARTISTS_CTE = f"""
    played_groups AS (
        SELECT
            provider,
            item_id,
            media_type,
            artists,
            COUNT(*) AS play_count,
            MIN(timestamp) AS first_played,
            MAX(MAX(duration)) OVER (PARTITION BY provider, item_id) AS duration
        FROM {DB_TABLE_PLAY_HISTORY}
        WHERE artists IS NOT NULL
            AND media_type = '{MediaType.TRACK.value}'
            AND userid IN :user_ids
            AND timestamp >= :cutoff_timestamp
            AND timestamp < :end_timestamp
            AND {PLAY_HISTORY_HIDDEN_FILTER}
        GROUP BY provider, item_id, media_type, artists
    ), normalized_artist_credits AS (
        SELECT
            played_groups.provider AS played_provider,
            played_groups.item_id AS played_item_id,
            played_groups.artists AS played_artists,
            played_groups.play_count,
            played_groups.first_played,
            played_groups.duration,
            CASE
                WHEN played_groups.provider = 'library'
                    THEN CAST(played_groups.item_id AS INTEGER)
                ELSE track_mappings.item_id
            END AS track_id,
            CASE
                WHEN json_extract(artist_data.value, '$.provider') = 'library'
                    THEN CAST(json_extract(artist_data.value, '$.item_id') AS TEXT)
                WHEN artist_mappings.item_id IS NOT NULL
                    THEN CAST(artist_mappings.item_id AS TEXT)
                ELSE json_extract(artist_data.value, '$.item_id')
            END AS item_id,
            CASE
                WHEN json_extract(artist_data.value, '$.provider') = 'library'
                    OR artist_mappings.item_id IS NOT NULL THEN 'library'
                ELSE json_extract(artist_data.value, '$.provider')
            END AS provider,
            json_extract(artist_data.value, '$.name') AS name,
            json_extract(artist_data.value, '$.image') AS image,
            artist_data.key AS credit_index
        FROM played_groups
        CROSS JOIN json_each(played_groups.artists) AS artist_data
        LEFT JOIN {DB_TABLE_PROVIDER_MAPPINGS} AS track_mappings
            ON {
    PROVIDER_MAPPING_JOIN.format(
        mapping="track_mappings",
        media_type="played_groups.media_type",
        item_id="played_groups.item_id",
        provider="played_groups.provider",
    )
}
        LEFT JOIN {DB_TABLE_PROVIDER_MAPPINGS} AS artist_mappings
            ON {
    PROVIDER_MAPPING_JOIN.format(
        mapping="artist_mappings",
        media_type=f"'{MediaType.ARTIST.value}'",
        item_id="json_extract(artist_data.value, '$.item_id')",
        provider="json_extract(artist_data.value, '$.provider')",
    )
}
    ), track_artists AS (
        SELECT
            track_id,
            item_id,
            provider,
            MAX(play_count) AS play_count,
            MIN(first_played) AS first_played,
            MAX(duration) AS duration,
            MAX(name) AS name,
            MAX(image) AS image
        FROM normalized_artist_credits
        GROUP BY played_provider, played_item_id, played_artists, track_id, item_id, provider
    )
"""
