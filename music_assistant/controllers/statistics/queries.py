"""Shared SQL fragments for completed-play statistics."""

from music_assistant_models.enums import MediaType

from music_assistant.constants import (
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_ALBUMS,
    DB_TABLE_LISTENING_SESSIONS,
    DB_TABLE_PLAY_HISTORY,
    DB_TABLE_PROVIDER_MAPPINGS,
    DB_TABLE_STATISTICS_HIDDEN_TRACKS,
    DB_TABLE_TRACKS,
)

# CTE that expands the hidden-tracks table to all matching
# (user_id, media_type, provider, item_id) quads once per query, covering direct,
# library-keyed and service-keyed hidden entries. Provider-domain plays (e.g. those
# recorded under "apple_music" rather than a specific instance) are covered by the
# additional UNION branches that select pm.provider_domain / pm2.provider_domain.
# Always include this via PLAY_HISTORY_EXCLUDED_CTE in the query's WITH clause before
# using PLAY_HISTORY_HIDDEN_FILTER.
_PLAY_HISTORY_EXCLUDED_PAIRS_SQL = f"""
    SELECT user_id, media_type, provider, item_id
    FROM {DB_TABLE_STATISTICS_HIDDEN_TRACKS}
    UNION
    SELECT h.user_id, h.media_type, pm.provider_instance AS provider, pm.provider_item_id AS item_id
    FROM {DB_TABLE_STATISTICS_HIDDEN_TRACKS} h
    JOIN {DB_TABLE_PROVIDER_MAPPINGS} pm
        ON pm.media_type = h.media_type
        AND pm.item_id = CAST(h.item_id AS INTEGER)
    WHERE h.provider = 'library'
    UNION
    SELECT h.user_id, h.media_type, pm.provider_domain AS provider, pm.provider_item_id AS item_id
    FROM {DB_TABLE_STATISTICS_HIDDEN_TRACKS} h
    JOIN {DB_TABLE_PROVIDER_MAPPINGS} pm
        ON pm.media_type = h.media_type
        AND pm.item_id = CAST(h.item_id AS INTEGER)
    WHERE h.provider = 'library'
    UNION
    SELECT h.user_id, h.media_type, 'library' AS provider, CAST(pm.item_id AS TEXT) AS item_id
    FROM {DB_TABLE_STATISTICS_HIDDEN_TRACKS} h
    JOIN {DB_TABLE_PROVIDER_MAPPINGS} pm
        ON pm.media_type = h.media_type
        AND (pm.provider_instance = h.provider OR pm.provider_domain = h.provider)
        AND pm.provider_item_id = h.item_id
    WHERE h.provider != 'library'
    UNION
    SELECT h.user_id, h.media_type, pm2.provider_instance AS provider, pm2.provider_item_id AS item_id
    FROM {DB_TABLE_STATISTICS_HIDDEN_TRACKS} h
    JOIN {DB_TABLE_PROVIDER_MAPPINGS} pm
        ON pm.media_type = h.media_type
        AND (pm.provider_instance = h.provider OR pm.provider_domain = h.provider)
        AND pm.provider_item_id = h.item_id
    JOIN {DB_TABLE_PROVIDER_MAPPINGS} pm2
        ON pm2.media_type = h.media_type
        AND pm2.item_id = pm.item_id
    WHERE h.provider != 'library'
    UNION
    SELECT h.user_id, h.media_type, pm2.provider_domain AS provider, pm2.provider_item_id AS item_id
    FROM {DB_TABLE_STATISTICS_HIDDEN_TRACKS} h
    JOIN {DB_TABLE_PROVIDER_MAPPINGS} pm
        ON pm.media_type = h.media_type
        AND (pm.provider_instance = h.provider OR pm.provider_domain = h.provider)
        AND pm.provider_item_id = h.item_id
    JOIN {DB_TABLE_PROVIDER_MAPPINGS} pm2
        ON pm2.media_type = h.media_type
        AND pm2.item_id = pm.item_id
    WHERE h.provider != 'library'
"""
# Named CTE fragment — prepend to any WITH clause that uses PLAY_HISTORY_HIDDEN_FILTER.
PLAY_HISTORY_EXCLUDED_CTE = f"excluded_plays AS MATERIALIZED ({_PLAY_HISTORY_EXCLUDED_PAIRS_SQL})"
# Simple lookup against the pre-materialized excluded_plays set.
# Usable in any WHERE clause whose outer FROM is play_history, provided
# PLAY_HISTORY_EXCLUDED_CTE appears earlier in the same WITH clause.
PLAY_HISTORY_HIDDEN_FILTER = f"""
    NOT EXISTS (
        SELECT 1 FROM excluded_plays
        WHERE excluded_plays.user_id = {DB_TABLE_PLAY_HISTORY}.userid
            AND excluded_plays.media_type = {DB_TABLE_PLAY_HISTORY}.media_type
            AND excluded_plays.provider = {DB_TABLE_PLAY_HISTORY}.provider
            AND excluded_plays.item_id = {DB_TABLE_PLAY_HISTORY}.item_id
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
# Listening seconds per item, keyed like PLAYED_ITEM_KEY_COLUMNS.
LISTENED_ITEMS_CTE = f"""
    played_pairs AS (
        SELECT
            provider,
            item_id,
            media_type,
            SUM(seconds) AS total_seconds,
            MAX(name) AS name,
            MAX(image) AS image
        FROM {DB_TABLE_LISTENING_SESSIONS}
        WHERE userid IN :user_ids
            AND media_type = :media_type
            AND timestamp >= :cutoff_timestamp
            AND timestamp < :end_timestamp
        GROUP BY provider, item_id, media_type
    ), listened_items AS (
        SELECT
            {PLAYED_ITEM_KEY_COLUMNS},
            played_pairs.media_type,
            played_pairs.total_seconds,
            played_pairs.name,
            played_pairs.image
        FROM played_pairs
        {PLAYED_ITEM_MAPPING_JOIN}
    )
"""
# Timed events for the time series: each row's `value` adds to the bucket of its `timestamp`.
PLAY_EVENTS_QUERY = f"""
    WITH {PLAY_HISTORY_EXCLUDED_CTE}
    SELECT timestamp, 1 AS value
    FROM {DB_TABLE_PLAY_HISTORY}
    WHERE userid IN :user_ids
        AND timestamp >= :cutoff_timestamp
        AND timestamp < :end_timestamp
        AND media_type IN :media_types
        AND {PLAY_HISTORY_HIDDEN_FILTER}
"""
LISTENING_EVENTS_QUERY = f"""
    SELECT timestamp, seconds AS value
    FROM {DB_TABLE_LISTENING_SESSIONS}
    WHERE userid IN :user_ids
        AND timestamp >= :cutoff_timestamp
        AND timestamp < :end_timestamp
        AND media_type IN :media_types
"""
# Seconds of listening: the length of each completed track, plus the recorded listening time of
# what has no track length. A track counts where it ended.
LISTENING_ACTIVITY_QUERY = f"""
    WITH played_pairs AS (
        SELECT provider, item_id, media_type, MAX(duration) AS duration
        FROM {DB_TABLE_PLAY_HISTORY}
        WHERE userid IN :user_ids
            AND media_type = '{MediaType.TRACK.value}'
            AND timestamp >= :cutoff_timestamp
            AND timestamp < :end_timestamp
        GROUP BY provider, item_id, media_type
    ), played_items AS (
        SELECT
            {PLAYED_ITEM_KEY_COLUMNS},
            played_pairs.provider AS played_provider,
            played_pairs.item_id AS played_item_id,
            played_pairs.duration
        FROM played_pairs
        {PLAYED_ITEM_MAPPING_JOIN}
    ), track_seconds AS (
        SELECT
            played_items.played_provider,
            played_items.played_item_id,
            {PLAY_SECONDS.format(plays="played_items")} AS seconds
        FROM played_items
        LEFT JOIN {DB_TABLE_TRACKS} AS tracks
            ON played_items.provider = 'library'
            AND tracks.item_id = CAST(played_items.item_id AS INTEGER)
    )
    SELECT plays.timestamp, track_seconds.seconds AS value
    FROM {DB_TABLE_PLAY_HISTORY} AS plays
    INNER JOIN track_seconds
        ON track_seconds.played_provider = plays.provider
        AND track_seconds.played_item_id = plays.item_id
    WHERE plays.userid IN :user_ids
        AND plays.media_type = '{MediaType.TRACK.value}'
        AND plays.timestamp >= :cutoff_timestamp
        AND plays.timestamp < :end_timestamp
        AND track_seconds.seconds > 0
    UNION ALL
    {LISTENING_EVENTS_QUERY}
"""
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
