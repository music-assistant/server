"""Tests that the library database keeps the statistics the query planner picks its plans from."""

import sqlite3
from contextlib import closing

from music_assistant_models.media_items import Artist, ProviderMapping

from music_assistant.helpers.database import DatabaseConnection
from music_assistant.mass import MusicAssistant

FILES = "filesystem_local--stats"


async def _add_artists(mass: MusicAssistant, count: int) -> None:
    """Add the given number of artists from a local music folder to the library."""
    for index in range(count):
        name = f"Artist {index}"
        await mass.music.artists.add_item_to_library(
            Artist(
                item_id=name,
                provider=FILES,
                name=name,
                provider_mappings={
                    ProviderMapping(
                        item_id=name,
                        provider_domain="filesystem_local",
                        provider_instance=FILES,
                        in_library=True,
                    )
                },
            )
        )


async def _analyzed_tables(database: DatabaseConnection) -> set[str]:
    """Return the tables that have query planner statistics."""
    if not await database.get_row("sqlite_master", {"type": "table", "name": "sqlite_stat1"}):
        return set()
    rows = await database.get_rows_from_query("SELECT DISTINCT tbl FROM sqlite_stat1", limit=0)
    return {row["tbl"] for row in rows}


async def test_startup_gives_a_library_without_statistics_its_statistics(
    music_mass: MusicAssistant,
) -> None:
    """A library left without statistics, as by a crash or a killed shutdown, gets them at startup."""
    music = music_mass.music
    await _add_artists(music_mass, 3)
    await music.database.close()
    with closing(sqlite3.connect(music.database.db_path)) as connection:
        connection.execute("DROP TABLE IF EXISTS sqlite_stat1")
        connection.commit()

    await music._setup_database()

    assert {"artists", "provider_mappings"} <= await _analyzed_tables(music.database)


async def test_database_maintenance_gives_newly_synced_tables_their_statistics(
    music_mass: MusicAssistant,
) -> None:
    """The maintenance that follows a sync analyzes the tables the sync filled since startup."""
    await _add_artists(music_mass, 3)

    await music_mass.music._cleanup_database()

    assert {"artists", "provider_mappings"} <= await _analyzed_tables(music_mass.music.database)
