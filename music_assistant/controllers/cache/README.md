# Cache Controller

This package provides a centralized caching layer backed by SQLite. All data stored in the cache goes through JSON serialization, ensuring consistent behavior regardless of when or how the data is retrieved.

## Responsibilities

- Store and retrieve JSON-serializable data with key/provider/category namespacing.
- Enforce data integrity: everything is stored as JSON, and a value that cannot be serialized raises `TypeError` in `set()`. A `use_cache` method stores its result in a background task, so there the failure is logged and the caller still gets its result.
- Support expiration, checksums, and persistent entries that survive cache clears.
- Provide a `base_class` parameter on `get()` to automatically reconstruct model objects from cached dicts using `from_dict()`.
- Provide a `use_cache` decorator for transparently caching provider/controller method results with automatic serialization and deserialization based on type annotations.
- Run scheduled cleanup of expired entries.
- Warn when the cache database exceeds the recommended maximum size on startup.

## Package Layout

- `controller.py`: main `CacheController` with get/set/delete/clear operations and database lifecycle.
- `constants.py`: shared constants (`DEFAULT_CACHE_EXPIRATION`, `MAX_CACHE_DB_SIZE_MB`, `SWR_FALLBACK_MAX_AGE`, `DB_SCHEMA_VERSION`) and the `BYPASS_CACHE` context variable.
- `helpers.py`: the `use_cache` decorator for provider/controller methods, and `forget_cached` to drop what it keeps of a method.

## Design Notes

- There is no in-memory cache layer. SQLite with WAL mode, mmap (30GB), a 64MB page cache, and `synchronous=normal` provides fast enough reads for all hot paths. This eliminates the inconsistency where an in-memory cache would return Python objects while the database returned deserialized dicts.
- All data passes through `json_dumps` on write and `json_loads` on read. A caller of `set()` passes plain data, so a model object goes in as `.to_dict()`. The result of a `use_cache` method may hold model objects, which are serialized for it (see `get_serializable_value` and `_json_default` in `music_assistant/helpers/json.py`). On the way out, the `base_class` parameter of `cache.get()` and of `use_cache` rebuilds the objects with `from_dict()`; a `use_cache` method without it is rebuilt from its return annotation.
- Two operations work on the stored rows without decoding their data: `has_data` tells whether a key holds something (an empty list, an empty mapping or null holds nothing), and `move_entries` moves the entries of a set of categories to another key, in place of the entries that key had. Moved entries keep their data, expiration and persistent flag. Deleting the entries of the other key and moving the entries are committed one after the other, not as one step.
- Cache entries are namespaced by `(category, provider, key)`. The `category` is an integer, `provider` and `key` are strings.
- Entries with `persistent=True` survive calls to `clear()` unless `include_persistent=True` is passed.
- Entries with `allow_expired_cache=True` survive the daily auto-cleanup task for 90 days past their expiry (`SWR_FALLBACK_MAX_AGE`), so they remain available as fallback data for the stale-while-revalidate path of `@use_cache`; after that they are removed. This is independent of `persistent`: `persistent` controls explicit `clear()` calls, `allow_expired_cache` controls auto-cleanup of expired rows.
- The `@use_cache` decorator accepts `allow_expired_cache=True` to enable stale-while-revalidate: an expired entry is returned immediately and a background refresh updates the cache for the next request. The `BYPASS_CACHE` context variable still forces a synchronous re-fetch.
- On a cache miss, `@use_cache` shares one execution of the wrapped method between concurrent callers on the same key, so a burst of identical requests costs a single provider call. Background work and other callers never share a fetch, as the fetch runs with the priority of the caller that started it: a user's call does not wait on a background fetch that the provider proxy budget holds back. Each caller gets its own copy of the result, because callers do adjust results in place (per-user podcast resume state, for one); the fetched objects themselves stay behind with the shared fetch, so the stored entry is written from data no caller has touched. A result that cannot be copied is shared instead, logged as a warning. The copy is made in a worker thread, as copying a long listing would hold up the event loop. A stale entry served under `allow_expired_cache` is likewise refreshed by a single background call, and a caller that bypasses the cache fetches on its own rather than joining or publishing a shared fetch.
- `forget_cached` drops what `@use_cache` keeps of a method for every call that starts with the given arguments, calls that pass further arguments included. A fetch that was already running when the entry was dropped does not store its result, and a caller that comes after the drop does not join that fetch, so a result from before the change cannot come back.
- The `BYPASS_CACHE` context variable, managed through `handle_refresh()`, forces cache misses for the duration of a context — useful for refresh operations.
- A daily cleanup task removes expired entries, those with `allow_expired_cache=True` once they are 90 days past their expiry. Databases that exceed the recommended max size (2GB) are logged with a warning at startup but kept in place.
