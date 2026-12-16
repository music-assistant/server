"""Tests for the AI Radio web search grounding module.

The module under test (music_assistant/providers/ai_radio/websearch.py) is
deliberately free of Music Assistant imports, so it is loaded standalone here
and the HTTP layer is replaced by a small fake aiohttp session. No network
access, no Music Assistant runtime required.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WEBSEARCH_PATH = (
    _REPO_ROOT / "music_assistant" / "providers" / "ai_radio" / "websearch.py"
)


def _load_websearch():
    spec = importlib.util.spec_from_file_location("ai_radio_websearch", _WEBSEARCH_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover
        raise ImportError(f"cannot load {_WEBSEARCH_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


websearch = _load_websearch()


def _clear_cache() -> None:
    websearch._CACHE.clear()


class FakeResponse:
    """Minimal stand-in for an aiohttp response context manager."""

    def __init__(self, status: int = 200, payload: Any = None) -> None:
        self.status = status
        self._payload = payload if payload is not None else {"results": []}

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def json(self, content_type: str | None = None) -> Any:
        return self._payload


class FakeSession:
    """Minimal stand-in for aiohttp.ClientSession.

    Maps each query string to a canned response; raises `error` for every
    request when set.
    """

    def __init__(
        self,
        responses: dict[str, FakeResponse] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._responses = responses or {}
        self._error = error
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def get(self, url: str, params: dict[str, Any] | None = None, timeout: Any = None):
        self.calls.append((url, params))
        if self._error is not None:
            raise self._error
        query = (params or {}).get("q", "")
        return self._responses.get(query, FakeResponse())


def _result_item(title: str, url: str, snippet: str = "") -> dict[str, Any]:
    return {
        "title": title,
        "url": url,
        "snippet": snippet,
        "source": "test_engine",
        "published": "",
    }


# --- build_queries heuristics ------------------------------------------------


def test_build_queries_force_always_searches() -> None:
    _clear_cache()
    queries = websearch.build_queries("Introduce the next song with energy.", "force")
    assert queries, "force mode must always produce at least one query"


def test_build_queries_allow_searches_on_news_prompts() -> None:
    _clear_cache()
    queries = websearch.build_queries("Give the top news headlines of the day.", "allow")
    assert queries == ["top world news today"]


def test_build_queries_allow_skips_mood_transitions() -> None:
    _clear_cache()
    queries = websearch.build_queries(
        "Smooth transition into the next track with a warm intro.", "allow"
    )
    assert queries == [], "mood transitions must stay prompt-only"


def test_build_queries_disabled_never_searches() -> None:
    _clear_cache()
    assert websearch.build_queries("top news headlines", "disabled") == []


def test_build_queries_artist_facts_from_songinfo() -> None:
    _clear_cache()
    queries = websearch.build_queries(
        "Tell us facts this artist is known for.",
        "allow",
        songinfo_ctx="Daft Punk - Get Lucky",
    )
    assert "Daft Punk facts known for" in queries


def test_build_queries_caps_and_dedupes() -> None:
    _clear_cache()
    queries = websearch.build_queries(
        "News headlines, the history and background of the artist, recent releases and tour.",
        "allow",
        songinfo_ctx="Abba - Waterloo",
    )
    assert len(queries) <= 3
    assert len(queries) == len(set(queries))


# --- format_results ----------------------------------------------------------


def test_format_results_empty_input() -> None:
    assert websearch.format_results([]) == ""


def test_format_results_block_structure_and_cap() -> None:
    results = [
        _result_item(f"Headline {i}", f"https://example.com/{i}", snippet="x" * 400)
        for i in range(30)
    ]
    block = websearch.format_results(results)
    lines = block.splitlines()
    assert lines[0] == "<search_results>"
    assert lines[-1] == "</search_results>"
    assert websearch._GROUNDING_INSTRUCTION in lines[-2]
    content_lines = lines[1:-2]
    assert content_lines, "expected at least one result line"
    # every numbered result line must fit the documented char budget
    assert sum(len(line) + 1 for line in content_lines) <= websearch.RESULT_BLOCK_CHAR_CAP
    numbered = [line for line in content_lines if re.match(r"^\d+\. ", line)]
    assert numbered, "expected numbered result lines"
    assert len(numbered) < len(results), "cap must trim oversized result sets"


# --- fetch_results -----------------------------------------------------------


def test_fetch_results_success_normalizes_payload() -> None:
    _clear_cache()

    async def run() -> list[dict[str, Any]]:
        session = FakeSession(
            {
                "daft punk facts known for": FakeResponse(
                    payload={
                        "results": [
                            {
                                "title": "Daft Punk",
                                "url": "https://example.com/daft-punk",
                                "content": "French electronic duo.",
                                "engine": ["wikipedia", "google"],
                                "publishedDate": "2026-12-01T00:00:00",
                            }
                        ]
                    }
                )
            }
        )
        return await websearch.fetch_results(
            "http://searxng.local:8080", "daft punk facts known for", session=session
        )

    results = asyncio.run(run())
    assert len(results) == 1
    item = results[0]
    assert item["title"] == "Daft Punk"
    assert item["source"] == "wikipedia"  # engine list collapses to first entry
    assert item["published"] == "2026-12-01T00:00:00"


def test_fetch_results_http_error_returns_empty() -> None:
    _clear_cache()

    async def run() -> list[dict[str, Any]]:
        session = FakeSession({"q": FakeResponse(status=500)})
        return await websearch.fetch_results(
            "http://searxng.local:8080", "q", session=session
        )

    assert asyncio.run(run()) == []


def test_fetch_results_connection_error_never_raises() -> None:
    _clear_cache()

    async def run() -> list[dict[str, Any]]:
        session = FakeSession(error=ConnectionError("connection refused"))
        return await websearch.fetch_results(
            "http://searxng.local:8080", "q", session=session
        )

    assert asyncio.run(run()) == []


def test_fetch_results_bad_payload_returns_empty() -> None:
    _clear_cache()

    async def run() -> list[dict[str, Any]]:
        session = FakeSession({"q": FakeResponse(payload=["not", "a", "dict"])})
        return await websearch.fetch_results(
            "http://searxng.local:8080", "q", session=session
        )

    assert asyncio.run(run()) == []


def test_fetch_results_uses_cache() -> None:
    _clear_cache()

    async def run() -> int:
        session = FakeSession({"q": FakeResponse()})
        await websearch.fetch_results("http://searxng.local:8080", "q", session=session)
        await websearch.fetch_results("http://searxng.local:8080", "q", session=session)
        return len(session.calls)

    assert asyncio.run(run()) == 1, "second identical query must hit the TTL cache"


# --- gather_search_block -----------------------------------------------------


def test_gather_search_block_disabled_mode_empty() -> None:
    _clear_cache()

    async def run() -> str:
        return await websearch.gather_search_block(
            "top news headlines", "disabled", url="http://searxng.local:8080"
        )

    assert asyncio.run(run()) == ""


def test_gather_search_block_empty_url_empty() -> None:
    _clear_cache()

    async def run() -> str:
        return await websearch.gather_search_block(
            "top news headlines", "force", url=""
        )

    assert asyncio.run(run()) == ""


def test_gather_search_block_failure_degrades_to_empty() -> None:
    _clear_cache()

    async def run() -> str:
        session = FakeSession(error=ConnectionError("unreachable"))
        return await websearch.gather_search_block(
            "top news headlines", "force", url="http://searxng.local:8080", session=session
        )

    assert asyncio.run(run()) == ""


def test_gather_search_block_merges_and_dedupes_queries() -> None:
    _clear_cache()
    shared = _result_item("Shared story", "https://example.com/shared")

    async def run() -> str:
        session = FakeSession(
            {
                "top world news today": FakeResponse(
                    payload={"results": [shared, _result_item("Other", "https://example.com/other")]}
                ),
                "Daft Punk facts known for": FakeResponse(
                    payload={"results": [shared, _result_item("Bio", "https://example.com/bio")]}
                ),
            }
        )
        return await websearch.gather_search_block(
            "News headlines and facts this artist is known for",
            "force",
            songinfo_ctx="Daft Punk - Get Lucky",
            url="http://searxng.local:8080",
            session=session,
        )

    block = asyncio.run(run())
    assert block.count("Shared story") == 1, "duplicate URLs across queries must merge"
    assert "Other" in block and "Bio" in block


if __name__ == "__main__":
    # stdlib runner so the suite also works where pytest is not installed
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as err:  # noqa: BLE001
                failures += 1
                print(f"FAIL {name}: {type(err).__name__}: {err}")
    print(f"\n{failures} failure(s)")
    sys.exit(1 if failures else 0)