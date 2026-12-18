"""Helper functions for the music controller."""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from dataclasses import fields, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from music_assistant_models.enums import ExternalID, ImageType, ProviderFeature
from music_assistant_models.errors import InvalidProviderID, InvalidProviderURI
from music_assistant_models.helpers import create_safe_string, get_global_cache_value
from music_assistant_models.media_items import (
    Artist,
    Audiobook,
    ItemMapping,
    MediaItemMetadata,
    MediaItemType,
    PodcastEpisode,
    ProviderMapping,
    SearchResults,
    Track,
)
from music_assistant_models.media_items.metadata import LifeSpan
from music_assistant_models.unique_list import UniqueList
from num2words import num2words
from rapidfuzz import fuzz, process, utils

from music_assistant.helpers.datetime import from_utc_timestamp
from music_assistant.helpers.external_ids import is_valid_isrc
from music_assistant.helpers.json import json_dumps
from music_assistant.helpers.uri import canonical_provider_url, discogs_id_from_url, parse_uri
from music_assistant.helpers.util import parse_optional_bool

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Collection, Iterable, Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from music_assistant_models.enums import MediaType

    from music_assistant.controllers.music.media.base import AudiobookSyncDetails
    from music_assistant.helpers.database import DatabaseConnection
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.music_provider import MusicProvider
    from music_assistant.providers.musicbrainz.models import MusicBrainzRecording

# the trigram tokenizer of the FTS5 search index cannot match
# search terms shorter than 3 characters
MIN_FTS_TERM_LENGTH: Final[int] = 3
MAX_FUZZY_SEARCH_CANDIDATES: Final[int] = 500

_GENRE_LOOKUP_TABLE: Final[str] = "temp.genre_lookup"
# the TEMP table is shared by everything on the library connection, so one user at a time
_genre_lookup_lock = asyncio.Lock()


class ResumePoint(NamedTuple):
    """Played state and resume position of an audiobook or episode, and when it was set."""

    fully_played: bool
    position_ms: int
    timestamp: datetime | None

    @classmethod
    def from_item(
        cls, item: Audiobook | PodcastEpisode | AudiobookSyncDetails
    ) -> ResumePoint | None:
        """Return the resume point set on an item, None when it has none."""
        if item.fully_played is None and item.resume_position_ms is None:
            return None
        return cls(
            bool(item.fully_played), item.resume_position_ms or 0, item.resume_position_timestamp
        )

    @classmethod
    def from_playlog_row(cls, row: Mapping[str, Any]) -> ResumePoint:
        """Return the resume point a media progress row holds."""
        return cls(
            parse_optional_bool(row["fully_played"]) or False,
            int((row["seconds_played"] or 0) * 1000),
            from_utc_timestamp(row["timestamp"]),
        )


def select_resume_point(
    provider_point: ResumePoint | None, playlog_point: ResumePoint | None
) -> ResumePoint | None:
    """
    Return the resume point to use out of the provider's and the one Music Assistant recorded.

    The newer one wins when both carry a timestamp, otherwise the furthest, finished first.

    :param provider_point: The resume point the provider reports.
    :param playlog_point: The resume point Music Assistant recorded for the user.
    """
    if provider_point is None or playlog_point is None:
        return provider_point or playlog_point
    if (
        provider_point.timestamp is not None
        and playlog_point.timestamp is not None
        and provider_point.timestamp != playlog_point.timestamp
    ):
        if provider_point.timestamp > playlog_point.timestamp:
            return provider_point
        return playlog_point
    # on a tie, Music Assistant's own record wins: nothing new to apply, so no redundant write
    return max(playlog_point, provider_point, key=lambda x: (x.fully_played, x.position_ms))


def search_name_match_clause(
    db_table: str, search_term: str, param_name: str, query_params: dict[str, Any]
) -> str:
    """
    Return a SQL WHERE fragment matching ``search_term`` as substring of the search_name column.

    :param db_table: The media item table to match against.
    :param search_term: The (already normalized) search term to match.
    :param param_name: Name of the query parameter to bind the search term to.
    :param query_params: Query parameters dict the search term is bound into.
    """
    if len(search_term) < MIN_FTS_TERM_LENGTH:
        # terms too short for the trigram index fall back to a LIKE scan
        query_params[param_name] = f"%{search_term}%"
        return f"{db_table}.search_name LIKE :{param_name}"
    # quote the term so it is interpreted as a plain (sub)string instead of
    # FTS5 query syntax; normalized search terms are alphanumeric only so
    # they can never contain quotes themselves
    query_params[param_name] = f'"{search_term}"'
    return (
        f"{db_table}.item_id IN "
        f"(SELECT rowid FROM {db_table}_fts WHERE {db_table}_fts MATCH :{param_name})"
    )


_NUMBER_WORD_TENS = ("twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
_NUMBER_WORD_UNITS = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
_NUMBER_WORD_TENS_PATTERN = "|".join(_NUMBER_WORD_TENS)
_NUMBER_WORD_UNITS_PATTERN = "|".join(_NUMBER_WORD_UNITS)
_NUMBER_WORD_TOKENS = (
    "zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    "fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|"
    "eighty|ninety|hundred|thousand|million|billion|trillion|and"
)
_NUMBER_WORD_COMPONENT = (
    rf"(?:(?:{_NUMBER_WORD_TENS_PATTERN})(?:{_NUMBER_WORD_UNITS_PATTERN})?|{_NUMBER_WORD_TOKENS})"
)
_NUMBER_WORD_PATTERN = re.compile(
    rf"\b{_NUMBER_WORD_COMPONENT}(?:[\s-]+{_NUMBER_WORD_COMPONENT})*\b",
    re.IGNORECASE,
)
_NUMBER_WORD_VALUES = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_NUMBER_WORD_SCALES = {
    "thousand": 1_000,
    "million": 1_000_000,
    "billion": 1_000_000_000,
    "trillion": 1_000_000_000_000,
}


def fuzzy_search_clause(
    db_table: str,
    search_terms: list[str],
    query_params: dict[str, Any],
    candidate_filter_parts: list[str] | None = None,
) -> str | None:
    """Return an overlap-filtered FTS candidate condition for fuzzy library matching."""
    clauses: list[str] = []
    for term_index, search_term in enumerate(search_terms):
        normalized_term = create_safe_string(search_term, True, True)
        if len(normalized_term) < MIN_FTS_TERM_LENGTH:
            if normalized_term.isdigit():
                like_clause = search_name_match_clause(
                    db_table, normalized_term, f"fuzzy_{term_index}_short", query_params
                )
                candidate_filters = " AND ".join(candidate_filter_parts or [])
                if candidate_filters:
                    candidate_filters = f" AND ({candidate_filters})"
                clauses.append(
                    f"{db_table}.item_id IN (SELECT {db_table}.item_id FROM {db_table} "
                    f"WHERE {like_clause}{candidate_filters} "
                    f"LIMIT {MAX_FUZZY_SEARCH_CANDIDATES})"
                )
            continue
        trigrams = list(
            dict.fromkeys(
                normalized_term[index : index + 3] for index in range(len(normalized_term) - 2)
            )
        )
        param_prefix = f"fuzzy_{term_index}"
        query_params[f"{param_prefix}_fts"] = " OR ".join(f'"{gram}"' for gram in trigrams)
        query_params.update(
            {f"{param_prefix}_gram_{index}": gram for index, gram in enumerate(trigrams)}
        )
        overlap_terms = [
            f"(instr({db_table}_fts.search_name, :{param_prefix}_gram_{index}) > 0)"
            for index in range(len(trigrams))
        ]
        overlap_score = " + ".join(overlap_terms)
        minimum_overlap = max(1, (len(trigrams) + 2) // 3)
        candidate_filters = " AND ".join(candidate_filter_parts or [])
        if candidate_filters:
            candidate_filters = f" AND ({candidate_filters})"
        clauses.append(
            f"{db_table}.item_id IN (SELECT {db_table}_fts.rowid FROM {db_table}_fts "
            f"JOIN {db_table} ON {db_table}.item_id = {db_table}_fts.rowid "
            f"WHERE {db_table}_fts MATCH :{param_prefix}_fts "
            f"AND ({overlap_score}) >= {minimum_overlap}{candidate_filters} "
            f"ORDER BY ({overlap_score}) DESC, {db_table}_fts.rowid "
            f"LIMIT {MAX_FUZZY_SEARCH_CANDIDATES})"
        )
    return f"({' OR '.join(clauses)})" if clauses else None


def fuzzy_search_items(
    search_query: str,
    items: Sequence[MediaItemType],
    limit: int,
    *,
    normalize_numbers: bool = False,
    whole_name_match: bool = False,
    score_cutoff: int = 80,
) -> list[MediaItemType]:
    """Return fuzzy matches sorted by RapidFuzz score, subject to the per-type limit."""
    if not items or limit <= 0:
        return []
    query = normalize_number_words(search_query) if normalize_numbers else search_query
    item_names = [
        normalize_number_words(item.name) if normalize_numbers else item.name for item in items
    ]
    matches = process.extract(
        query,
        item_names,
        scorer=fuzz.ratio if whole_name_match else fuzz.WRatio,
        processor=utils.default_process,
        score_cutoff=score_cutoff,
        limit=limit,
    )
    return [items[index] for _, _, index in matches]


def normalize_number_words(value: str) -> str:
    """Normalize spoken number words as a sequence of digits."""

    def replace_number_words(match: re.Match[str]) -> str:
        number_words = []
        for word in re.split(r"[\s-]+", match.group().casefold()):
            if word == "and":
                continue
            if word in _NUMBER_WORD_VALUES or word in _NUMBER_WORD_SCALES or word == "hundred":
                number_words.append(word)
                continue
            for tens in _NUMBER_WORD_TENS:
                unit = word.removeprefix(tens)
                if unit in _NUMBER_WORD_UNITS:
                    number_words.extend((tens, unit))
                    break
            else:
                return match.group()
        if not number_words:
            return match.group()

        def normalize_group(words: list[str]) -> str:
            has_hundred = "hundred" in words
            values: list[int] = []
            index = 0
            while index < len(words):
                word = words[index]
                if word == "hundred":
                    values.append(-1)
                    index += 1
                    continue
                number = _NUMBER_WORD_VALUES[word]
                if (
                    number in range(20, 100, 10)
                    and index + 1 < len(words)
                    and 0 <= _NUMBER_WORD_VALUES.get(words[index + 1], -1) < 10
                ):
                    number += _NUMBER_WORD_VALUES[words[index + 1]]
                    index += 1
                values.append(number)
                index += 1

            if not has_hundred:
                return "".join(str(number) for number in values) or "0"

            group_value = 0
            for number in values:
                if number == -1:
                    group_value = max(group_value, 1) * 100
                else:
                    group_value += number
            return str(group_value)

        if not any(word in _NUMBER_WORD_SCALES or word == "hundred" for word in number_words):
            return normalize_group(number_words)

        total = 0
        group_words: list[str] = []
        has_scale = False
        for word in number_words:
            if word not in _NUMBER_WORD_SCALES:
                group_words.append(word)
                continue
            total += int(normalize_group(group_words or ["one"])) * _NUMBER_WORD_SCALES[word]
            group_words = []
            has_scale = True
        if (
            has_scale
            and len(group_words) > 1
            and all(word == "zero" or word in _NUMBER_WORD_UNITS for word in group_words)
        ):
            return f"{total}{''.join(str(_NUMBER_WORD_VALUES[word]) for word in group_words)}"
        return str(total + int(normalize_group(group_words)))

    return _NUMBER_WORD_PATTERN.sub(replace_number_words, value)


def number_search_variants(value: str) -> list[str]:
    """Return distinct English word and digit variants of a search query."""
    variants: set[str] = set()
    normalized = normalize_number_words(value)
    if normalized.casefold() != value.casefold():
        variants.add(normalized)
    if not re.search(r"\d+", value):
        return sorted(variants)

    def replace_numbers(*, colloquial: bool) -> str:
        def replace_number(match: re.Match[str]) -> str:
            number = int(match.group())
            if colloquial and 100 < number < 1000 and number % 100:
                hundreds, remainder = divmod(number, 100)
                return f"{num2words(hundreds, lang='en')} {num2words(remainder, lang='en')}"
            return str(num2words(number, lang="en"))

        return re.sub(r"\d+", replace_number, value)

    for variant in (replace_numbers(colloquial=False), replace_numbers(colloquial=True)):
        if variant.casefold() != value.casefold():
            variants.add(variant)
    return sorted(variants)


def copy_search_providers(
    providers: Iterable[MusicProvider],
    media_type: MediaType,
    mappings: Iterable[ProviderMapping],
    allowed: Collection[str] | None,
    preferred: Collection[str],
) -> list[MusicProvider]:
    """
    Return the streaming services to search for a copy of an item, in search order.

    One account of each service the item has no copy on, the playback user's own accounts first.

    :param providers: The music providers to choose from.
    :param media_type: The media type of the item.
    :param mappings: The copies the item has.
    :param allowed: The provider instances that may serve the playback, None for all.
    :param preferred: The provider instances the playback user owns.
    """
    known_domains = {mapping.provider_domain for mapping in mappings}
    candidates: dict[str, MusicProvider] = {}
    # one account per service: a copy found on it widens to its other accounts anyway
    for provider in sorted(providers, key=lambda provider: provider.instance_id not in preferred):
        if (
            provider.domain in known_domains
            or provider.domain in candidates
            or (allowed is not None and provider.instance_id not in allowed)
            or not provider.available
            or not provider.is_streaming_provider
            or ProviderFeature.SEARCH not in provider.supported_features
            or media_type not in provider.supported_media_types
        ):
            continue
        candidates[provider.domain] = provider
    return list(candidates.values())


@asynccontextmanager
async def genre_lookup_table(
    database: DatabaseConnection, raw_name_to_genres: Mapping[str, Sequence[int]]
) -> AsyncGenerator[str]:
    """
    Hold the ``(raw_name, genre_id)`` pairs in an indexed TEMP table and yield its name.

    Raw names are lowercased so they can be joined on ``LOWER(TRIM(g.value))``. Only one scope
    holds the table at a time, so scopes must not be nested; the table is emptied on exit.

    :param database: The library database connection to hold the table on.
    :param raw_name_to_genres: The genre ids each raw genre name resolves to.
    """
    # one JSON param instead of a param per pair keeps huge libraries under SQLite's variable limit
    pairs = [[name, gid] for name, gids in raw_name_to_genres.items() for gid in gids]
    async with _genre_lookup_lock:
        # a TEMP table because SQLite does not index a json_each CTE and would scan it
        # for every genre value of every row
        await database.execute(
            f"CREATE TEMP TABLE IF NOT EXISTS {_GENRE_LOOKUP_TABLE}("
            "raw_name TEXT NOT NULL, genre_id INTEGER NOT NULL, "
            "PRIMARY KEY(raw_name, genre_id)) WITHOUT ROWID"
        )
        try:
            # names that only differ in case lower to the same pair
            await database.execute(
                f"INSERT OR IGNORE INTO {_GENRE_LOOKUP_TABLE}(raw_name, genre_id) "
                "SELECT LOWER(json_extract(value, '$[0]')), json_extract(value, '$[1]') "
                "FROM json_each(:pairs)",
                {"pairs": json_dumps(pairs)},
            )
            yield _GENRE_LOOKUP_TABLE
        finally:
            # emptied instead of dropped: a DROP fails while another statement on the
            # shared connection is still in progress
            await database.execute(f"DELETE FROM {_GENRE_LOOKUP_TABLE}")
            await database.commit()


def sort_search_result[SortItemT: MediaItemType | ItemMapping](
    search_query: str,
    items: Sequence[SortItemT],
) -> UniqueList[SortItemT]:
    """Sort search results on priority/preference."""
    scored_items: list[tuple[int, SortItemT]] = []
    # search results are already sorted by (streaming) providers on relevance
    # but we prefer exact name matches and library items so we simply put those
    # on top of the list.
    safe_title_str = create_safe_string(search_query)
    if " - " in search_query:
        artist_name, title_alt = search_query.split(" - ", 1)
        safe_title_alt = create_safe_string(title_alt)
        safe_artist_str = create_safe_string(artist_name)
    else:
        safe_artist_str = None
        safe_title_alt = None
    for item in items:
        score = 0
        if create_safe_string(item.name) not in (safe_title_str, safe_title_alt):
            # literal name match is mandatory to get a score at all
            continue
        # bonus point if artist provided and exact match
        if safe_artist_str:
            artist: Artist | ItemMapping
            for artist in getattr(item, "artists", []):
                if create_safe_string(artist.name) == safe_artist_str:
                    score += 1
        # bonus point for library items
        if item.provider == "library":
            score += 1
        scored_items.append((score, item))
    scored_items.sort(key=lambda x: x[0], reverse=True)
    # combine it all with uniquelist, so this will deduplicated by default
    # note that streaming provider results are already (most likely) sorted on relevance
    # so we add all remaining items in their original order. We just prioritize
    # exact name matches and library items.
    return UniqueList([*[x[1] for x in scored_items], *items])


def filter_search_results(
    results: SearchResults,
    provider_domain: str,
    skip_item_ids: set[tuple[MediaType, str, str]] | None,
) -> SearchResults:
    """
    Return a copy of the given search results without the items in skip_item_ids.

    :param results: The search results to filter.
    :param provider_domain: Domain of the provider the results originate from.
    :param skip_item_ids: Set of (media_type, provider_domain, item_id) tuples to filter out.
    """
    if not skip_item_ids:
        return results

    def _keep(item: MediaItemType | ItemMapping) -> bool:
        return (item.media_type, provider_domain, item.item_id) not in skip_item_ids

    # build a new SearchResults object as the original may be a (shared) cached object
    return SearchResults(
        artists=[x for x in results.artists if _keep(x)],
        albums=[x for x in results.albums if _keep(x)],
        genres=[x for x in results.genres if _keep(x)],
        tracks=[x for x in results.tracks if _keep(x)],
        playlists=[x for x in results.playlists if _keep(x)],
        radio=[x for x in results.radio if _keep(x)],
        audiobooks=[x for x in results.audiobooks if _keep(x)],
        podcasts=[x for x in results.podcasts if _keep(x)],
        sound_effects=[x for x in results.sound_effects if _keep(x)],
    )


def metadata_for_update(
    stored: MediaItemMetadata,
    update: MediaItemMetadata,
    overwrite: bool,
    stored_mappings: Iterable[ProviderMapping] = (),
    update_mappings: Iterable[ProviderMapping] = (),
) -> MediaItemMetadata:
    """
    Return the metadata to store for a library item update.

    An overwrite replaces the stored metadata, unless the given item carries none at
    all: providers embed a bare stub of an album or artist in their track payloads.
    The images of the other music sources the item is linked to are kept, the way
    provider_mappings_for_update keeps their mappings, so a refresh from one user's
    source does not drop the artwork of another user's source.

    :param stored: Metadata currently stored for the library item.
    :param update: Metadata of the item as delivered by the provider.
    :param overwrite: Whether the given item replaces the stored one.
    :param stored_mappings: Provider mappings currently stored for the library item.
    :param update_mappings: Provider mappings of the item as delivered by the provider.
    """
    if overwrite and any(getattr(update, field.name) for field in fields(update)):
        update_sources = {x.provider_instance for x in update_mappings} | {
            x.provider_domain for x in update_mappings
        }
        kept_sources = {
            x.provider_instance
            for x in stored_mappings
            if x.provider_instance not in update_sources
        }
        for image in stored.images or ():
            if image.provider in kept_sources:
                update.add_image(image)
        return update
    return merge_metadata(stored, update)


def merge_metadata(stored: MediaItemMetadata, update: MediaItemMetadata) -> MediaItemMetadata:
    """
    Merge new metadata into the stored metadata (in-place), only filling in what is missing.

    Unlike ``MediaItemMetadata.update`` alone, a partially known life span (e.g. only a birth
    date from a local NFO file) is completed with the missing dates from the new values.

    :param stored: Metadata to update in-place.
    :param update: New metadata values.
    """
    cur_span, new_span = stored.life_span, update.life_span
    stored.update(update)
    if cur_span and new_span:
        stored.life_span = LifeSpan(
            begin=cur_span.begin or new_span.begin,
            end=cur_span.end or new_span.end,
            ended=cur_span.ended or new_span.ended,
        )
    return stored


def provider_mappings_for_update(
    stored: Iterable[ProviderMapping], update: Iterable[ProviderMapping], overwrite: bool
) -> set[ProviderMapping]:
    """
    Return the provider mappings to store for a library item update.

    An overwrite replaces the mappings of the providers the given item comes from, so a
    changed item id (a moved file) drops its stale row, and keeps the mappings written
    by the other providers the item is linked to.

    :param stored: Provider mappings currently stored for the library item.
    :param update: Provider mappings of the item as delivered by the provider.
    :param overwrite: Whether the given item replaces the stored one.
    """
    if not overwrite:
        return {*update, *stored}
    updated_instances = {mapping.provider_instance for mapping in update}
    return {
        *update,
        *(mapping for mapping in stored if mapping.provider_instance not in updated_instances),
    }


def usable_thumb(
    images: Iterable[dict[str, Any]] | None, hidden_sources: AbstractSet[str]
) -> dict[str, Any] | None:
    """
    Return the first thumb of a library item's stored (raw) images the viewer can be shown.

    :param images: The stored (raw) images of the item.
    :param hidden_sources: Music sources hidden from the viewer.
    """
    # same semantics as the MediaItem.available property: an empty cache means unknown
    available_providers: AbstractSet[str] = get_global_cache_value("available_providers") or set()
    return next(
        (
            image
            for image in images or ()
            if image["type"] == ImageType.THUMB.value
            and (
                image.get("remotely_accessible")
                or (
                    image["provider"] not in hidden_sources
                    and (not available_providers or image["provider"] in available_providers)
                )
            )
        ),
        None,
    )


def preferred_thumb(
    images: Iterable[dict[str, Any]] | None, hidden_sources: AbstractSet[str]
) -> dict[str, Any] | None:
    """
    Return the thumb to show of a library item's stored (raw) images.

    A library item can carry the artwork of several music sources, not all of which the
    viewer can be shown. The first thumb that can be shown is preferred, falling back to
    the first thumb.

    :param images: The stored (raw) images of the item.
    :param hidden_sources: Music sources hidden from the viewer.
    """
    thumbs = [image for image in images or () if image["type"] == ImageType.THUMB.value]
    return usable_thumb(thumbs, hidden_sources) or (thumbs[0] if thumbs else None)


def sibling_instance_mappings(
    mass: MusicAssistant, mappings: Iterable[ProviderMapping], mapped: Iterable[ProviderMapping]
) -> list[ProviderMapping]:
    """
    Return copies of the mappings for the other instances of the same streaming provider.

    :param mappings: Provider mappings to copy.
    :param mapped: Provider mappings the item already has; their instances get no copy.
    """
    mappings = list(mappings)
    mapped_instances = {x.provider_instance for x in (*mapped, *mappings)}
    copies: list[ProviderMapping] = []
    for mapping in mappings:
        if mapping.is_unique:
            continue
        # unavailable instances count too: a mapping they hold must not be taken over
        # once they are back
        for instance in mass.music.get_provider_instances(
            mapping.provider_domain, return_unavailable=True
        ):
            if instance.instance_id in mapped_instances or not instance.is_streaming_provider:
                continue
            # whether the other instance holds the item in its library is unknown
            copies.append(replace(mapping, provider_instance=instance.instance_id, in_library=None))
            mapped_instances.add(instance.instance_id)
    return copies


async def provider_mappings_from_urls(
    mass: MusicAssistant,
    urls: Iterable[str],
    media_type: MediaType,
    exclude_domains: AbstractSet[str],
) -> list[ProviderMapping]:
    """
    Return provider mappings for the streaming service links of a media item.

    A link only becomes a mapping when it names an item on a loaded music provider
    unambiguously: a provider linked to several different items is left out, as is one
    that is not loaded.

    :param mass: MusicAssistant instance.
    :param urls: Public URLs of the item on streaming services (e.g. MusicBrainz URL relations).
    :param media_type: Media type the URLs must point to.
    :param exclude_domains: Provider domains to leave out, e.g. those the item is already
        mapped to.
    """
    # the ids a provider is linked with, each with the URL it came from
    ids_by_domain: dict[str, dict[str, str]] = {}
    for url in urls:
        if not url.startswith(("http://", "https://")):
            continue
        try:
            url_media_type, domain, item_id = await parse_uri(url, validate_id=True)
        except InvalidProviderURI, InvalidProviderID:
            continue
        if domain == "builtin" or url_media_type != media_type or domain in exclude_domains:
            continue
        ids_by_domain.setdefault(domain, {}).setdefault(item_id, url)
    mappings: list[ProviderMapping] = []
    for domain, item_ids in sorted(ids_by_domain.items()):
        if len(item_ids) != 1:
            continue
        instances = mass.music.get_provider_instances(domain, return_unavailable=True)
        if not instances:
            continue
        # an available instance is preferred, an unavailable one still maps the item
        available = [provider for provider in instances if provider.available]
        ((item_id, url),) = item_ids.items()
        mappings.append(
            ProviderMapping(
                item_id=item_id,
                provider_domain=domain,
                provider_instance=min(provider.instance_id for provider in available or instances),
                available=True,
                in_library=False,
                url=canonical_provider_url(domain, media_type, item_id) or url,
            )
        )
    return mappings


def mappings_within_sources(
    candidates: Iterable[ProviderMapping], sources: Sequence[MusicProvider]
) -> list[ProviderMapping]:
    """
    Return the candidates that name one of the given music sources.

    A candidate stays on its own instance when that is an available source; otherwise it
    moves to the first available instance the sources have of its service, failing that to
    the first there is. One on a service they do not include is left out.
    """
    available = {source.instance_id for source in sources if source.available}
    first_by_domain: dict[str, str] = {}
    for source in sorted(sources, key=lambda source: not source.available):
        first_by_domain.setdefault(source.domain, source.instance_id)
    within: list[ProviderMapping] = []
    for candidate in candidates:
        if candidate.provider_instance in available:
            within.append(candidate)
        elif instance := first_by_domain.get(candidate.provider_domain):
            within.append(replace(candidate, provider_instance=instance))
    return within


def discogs_external_id(
    urls: Iterable[str], media_type: MediaType
) -> tuple[ExternalID, str] | None:
    """
    Return the Discogs external id among the links of a media item, if any.

    :param urls: Public URLs of the item (e.g. MusicBrainz URL relations).
    :param media_type: Media type of the item: ARTIST or ALBUM.
    """
    discogs_ids = {
        discogs_id for url in urls if (discogs_id := discogs_id_from_url(url, media_type))
    }
    # links to several Discogs entries identify none of them
    if len(discogs_ids) != 1:
        return None
    return (ExternalID.DISCOGS, discogs_ids.pop())


def fill_track_from_recording(track: Track, recording: MusicBrainzRecording) -> bool:
    """
    Fill a track's MusicBrainz recording id and ISRCs in from its recording.

    A recording id the track already carries is kept.

    :param track: The track to fill in.
    :param recording: The MusicBrainz recording the track is.
    :return: Whether the track gained its recording id or an ISRC.
    """
    known_ids = set(track.external_ids)
    if not track.mbid:
        track.mbid = recording.id
    for isrc in recording.isrcs or ():
        if is_valid_isrc(isrc):
            track.add_external_id(ExternalID.ISRC, isrc)
    return track.external_ids != known_ids
