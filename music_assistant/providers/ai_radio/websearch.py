"""Web search grounding for AI Radio sections.

Queries a self-hosted SearXNG instance for current information and formats the
results into a <search_results> prompt block that the AI engine is told to use
as the only source of truth for current-events and artist-fact claims.

The module is deliberately free of Music Assistant imports and environment
reads so it can be unit tested standalone: the caller (runtime.py) passes the
configured provider URL, result limit and timeout, and may pass the shared
``mass.http_session`` to reuse connections.

Never raises into the render pipeline: every failure path logs a warning and
returns ``[]`` or ``""`` so a search outage degrades to the prompt-only
behaviour instead of breaking a section.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import aiohttp

LOGGER = logging.getLogger(__name__)

# defaults mirrored by the plugin config entries (constants.py); the runtime
# always passes explicit values from the provider configuration
DEFAULT_MAX_RESULTS = 5
DEFAULT_TIMEOUT_SECONDS = 6

# Hard cap on the formatted block so it cannot crowd out the section prompt.
RESULT_BLOCK_CHAR_CAP = 1200

# Simple per-query TTL cache: news sections re-render across shows and the
# underlying results do not move that fast.
CACHE_TTL_SECONDS = 20 * 60
_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}

# Keywords that mark a prompt as fact-seeking (allow mode searches on these).
FACT_SEEKING_KEYWORDS = (
    "news",
    "headline",
    "fact",
    "history",
    "known for",
    "background",
    "release",
    "released",
    "tour",
    "born",
    "biography",
    "bio",
    "chart",
    "interview",
    "award",
    "recent",
    "current",
    "today",
)

# Keywords that specifically mark a news-bulletin prompt.
NEWS_KEYWORDS = ("news", "headline", "bulletin", "current events", "world news")

_GROUNDING_INSTRUCTION = (
    "Use ONLY the facts above for current-events or artist-fact claims. "
    "If nothing relevant is included, omit the claim; never invent."
)


def build_queries(
    section_prompt: str, web_mode: str, songinfo_ctx: str = ""
) -> list[str]:
    """Return the list of SearXNG queries for a section, or [] when no search.

    force mode always searches. allow mode searches only when the prompt
    signals fact-seeking (transitions stay prompt-only — searching moods
    adds noise). The heuristic is intentionally small and documented; it can
    be widened per section later.
    """
    if web_mode not in ("allow", "force"):
        return []
    prompt_lower = (section_prompt or "").lower()

    queries: list[str] = []

    is_news = any(kw in prompt_lower for kw in NEWS_KEYWORDS)
    is_fact_seeking = any(kw in prompt_lower for kw in FACT_SEEKING_KEYWORDS)

    if is_news:
        queries.append("top world news today")

    # Artist-fact query: extract the artist from the songinfo context
    # (format "Artist - Title" produced by helpers.track_songinfo).
    if songinfo_ctx and is_fact_seeking:
        artist = songinfo_ctx.split(" - ")[0].strip()
        if artist:
            queries.append(f"{artist} facts known for")

    if web_mode == "allow" and not queries and is_fact_seeking:
        # No news/artist match but the prompt asks for facts: use the prompt.
        cleaned = re.sub(r"<[^>]+>", " ", section_prompt).strip()
        if cleaned:
            queries.append(cleaned[:200])

    if web_mode == "force" and not queries:
        # force always searches; fall back to the prompt text itself.
        cleaned = re.sub(r"<[^>]+>", " ", section_prompt).strip()
        if cleaned:
            queries.append(cleaned[:200])

    # Dedupe, preserve order, cap at 3.
    seen: list[str] = []
    for q in queries:
        q = q.strip()
        if q and q not in seen:
            seen.append(q)
    return seen[:3]


async def fetch_results(
    url: str,
    query: str,
    *,
    session: aiohttp.ClientSession | None = None,
    max_results: int = DEFAULT_MAX_RESULTS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    time_range: str | None = None,
    categories: str | None = None,
    language: str = "en",
) -> list[dict[str, Any]]:
    """Query a SearXNG instance for one query.

    Returns a list of {title, url, snippet, source, published} dicts.

    Never raises: any error/timeout/empty response logs a warning and returns
    []. Pass an existing aiohttp session (e.g. self.mass.http_session) to reuse
    connections; otherwise a short-lived session is created.
    """
    url = (url or "").strip().rstrip("/")
    query = (query or "").strip()
    if not url or not query:
        return []

    # Cache lookup
    now = time.monotonic()
    cached = _CACHE.get(query)
    if cached is not None:
        ts, results = cached
        if now - ts < CACHE_TTL_SECONDS:
            return results
        del _CACHE[query]

    params: dict[str, str | int] = {
        "q": query,
        "format": "json",
        "language": language,
        "safesearch": "1",
    }
    if time_range:
        params["time_range"] = time_range
    if categories:
        params["categories"] = categories

    request_timeout = aiohttp.ClientTimeout(total=timeout)
    own_session = session is None
    if own_session:
        session = aiohttp.ClientSession(timeout=request_timeout)
    try:
        async with session.get(
            f"{url}/search", params=params, timeout=request_timeout
        ) as response:
            if response.status >= 400:
                LOGGER.warning(
                    "AI Radio web search failed: SearXNG returned %d for query %r",
                    response.status,
                    query,
                )
                return []
            payload = await response.json(content_type=None)
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001 — degrade, never raise into renders
        LOGGER.warning("AI Radio web search failed: %s: %s", type(err).__name__, err)
        return []
    finally:
        if own_session and session is not None:
            await session.close()

    if not isinstance(payload, dict):
        LOGGER.warning("AI Radio web search failed: unexpected payload for %r", query)
        return []

    raw_results = payload.get("results", [])
    if not isinstance(raw_results, list):
        return []

    results: list[dict[str, Any]] = []
    for item in raw_results[:max_results]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        item_url = str(item.get("url") or "").strip()
        if not title and not item_url:
            continue
        source = item.get("engine")
        if isinstance(source, list):
            source = source[0] if source else ""
        results.append(
            {
                "title": title,
                "url": item_url,
                "snippet": str(item.get("content") or "").strip(),
                "source": str(source or "").strip(),
                "published": str(
                    item.get("publishedDate") or item.get("pubdate") or ""
                ).strip(),
            }
        )

    _CACHE[query] = (now, results)
    return results


def format_results(results: list[dict[str, Any]]) -> str:
    """Format search results into the <search_results> prompt block.

    Numbered 'title — snippet (source, published)' lines, hard-capped at
    RESULT_BLOCK_CHAR_CAP, followed by the grounding instruction. Returns ""
    for empty input.
    """
    if not results:
        return ""
    lines: list[str] = []
    budget = RESULT_BLOCK_CHAR_CAP
    for index, item in enumerate(results, start=1):
        title = item.get("title") or "(untitled)"
        snippet = item.get("snippet") or ""
        source = item.get("source") or ""
        published = item.get("published") or ""
        parts = [f"{index}. {title}"]
        if snippet:
            # Keep snippets short; the block is capped anyway.
            if len(snippet) > 300:
                snippet = snippet[:297] + "..."
            parts.append(f"   {snippet}")
        meta_bits = [b for b in (source, published) if b]
        if meta_bits:
            parts.append(f"   ({', '.join(meta_bits)})")
        line = "\n".join(parts)
        if len(line) > budget:
            break
        lines.append(line)
        budget -= len(line) + 1
    if not lines:
        return ""
    block = (
        "<search_results>\n"
        + "\n".join(lines)
        + f"\n{_GROUNDING_INSTRUCTION}\n</search_results>"
    )
    return block


async def gather_search_block(
    section_prompt: str,
    web_mode: str,
    songinfo_ctx: str = "",
    *,
    url: str,
    session: aiohttp.ClientSession | None = None,
    max_results: int = DEFAULT_MAX_RESULTS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> str:
    """Build queries, fetch results concurrently, format one <search_results> block.

    Returns "" when web_mode is disabled, no queries match, the URL is empty,
    or every fetch fails. Never raises.
    """
    queries = build_queries(section_prompt, web_mode, songinfo_ctx)
    if not queries:
        return ""
    if not (url or "").strip():
        return ""

    fetches = await asyncio.gather(
        *(
            fetch_results(
                url,
                q,
                session=session,
                max_results=max_results,
                timeout=timeout,
            )
            for q in queries
        ),
        return_exceptions=True,
    )

    # Merge, dedupe by URL, preserve order across queries.
    merged: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for fetched in fetches:
        if isinstance(fetched, BaseException):
            LOGGER.warning("AI Radio web search failed: %s", fetched)
            continue
        for item in fetched:
            dedupe_key = item.get("url") or item.get("title")
            if dedupe_key in seen_urls:
                continue
            seen_urls.add(dedupe_key)
            merged.append(item)

    if not merged:
        LOGGER.warning(
            "AI Radio web search returned no results for queries: %s", queries
        )
        return ""

    LOGGER.debug(
        "AI Radio web search: %d queries, %d unique results", len(queries), len(merged)
    )
    return format_results(merged)