# Profiler

A debugging aid to diagnose performance issues (high CPU, memory growth, audio dropouts)
on a running Music Assistant server — no shell access needed. **This is not a regular
provider**: only install it temporarily while investigating an issue (or when asked to in
a support request) and uninstall it when done.

## Workflow

1. Install the Profiler provider (Settings → Providers → Add provider → Profiler).
2. Let it run while you reproduce the issue (measurements start immediately).
3. Download the diagnostics from Settings → Diagnostics: while the Profiler is installed the
   dump carries its full report (with a day of recorder history at one sample per five
   minutes) as `provider.profiler.profiler`. The `profiler/report` API command builds the same kind
   of report at full recorder resolution, by default for the last 30 minutes and without
   the object census (`recorder_minutes` and `include_object_census` widen it), and also
   saves it as `report.json` / `report.md` in the `profiler` folder inside the server data
   directory.
4. Attach the file to a GitHub issue or hand it to the LLM of your choice for analysis.
5. Uninstall the provider.

The report contains only code identifiers (function names, file:line locations),
counters and byte/time metrics — no media titles, paths, URLs, account names or other
personal data — so it is safe to share publicly.

## What is measured (continuously, while installed)

- **Flight recorder** — every 10 seconds a sample of RSS memory (total, anonymous and
  file-backed), the container's reported memory, CPU%, event-loop lag, the longest garbage
  collection, asyncio task count, websocket clients, ffmpeg child processes, events/sec and
  log errors/sec is stored in a 24h in-memory ring (and appended to `stats.csv`). This
  answers "what happened at 3am".
- **Event-loop lag monitor** — samples scheduling delay every 0.5s. High lag means
  something is blocking the event loop (the usual cause of audio dropouts and a
  sluggish UI).
- **Garbage collection timer** — times every collection of Python's garbage collector, per
  generation. A collection holds the GIL, so the event loop waits for it whichever thread
  runs it. The server leaves the objects that exist once it has started out of garbage
  collection, so a full collection only walks the objects created since, until a provider of
  the start is unloaded: that gives them back, and the full collections are as long as before
  until the next start. The full collection the server runs right before that freeze usually
  shows up as the first long pause of generation 2.
- **Event & error counters** — events on the MA event bus counted by type; WARNING+
  log records counted by source location/level/exception type (never message content).
- **CPU profile windows** (periodic capture default off, config option; 60s window every 30
  minutes when enabled) — yappi profile with CPU clock; top functions are included in the
  report and the full `.pstats` files (last 10) are kept in the profiler storage folder for
  offline analysis. Python code runs several times slower while a window is captured, so
  playback can stutter on a busy server; use the "Profile now" button in the provider
  settings to capture a window on demand while reproducing an issue.
- **Memory allocation tracking** (default off, config option) — tracemalloc-based top
  allocation sites plus growth between reports. Adds overhead to every allocation; only
  enable when hunting a memory leak.

Idle overhead is negligible: apart from the 10s sampler, 0.5s lag probe and cheap
counters, nothing runs unless a CPU profile window is active or allocation tracking is on.

## The report

`profiler/report` (admin only) returns one self-describing JSON object:

| Section | Contents |
| --- | --- |
| `server` | MA version, python/platform, uptime |
| `config_summary` | provider counts by type, player counts, library sizes |
| `memory` | RSS/VMS with the anonymous/file-backed split, cgroup memory accounting, gc stats (including the objects frozen at the start), thread/fd/task counts, optional object census & tracemalloc |
| `event_loop` | lag avg/max (last minute + max since load) |
| `garbage_collection` | collections, total and longest pause per generation since load; the last collections of 50 ms or more with their time |
| `asyncio_tasks` | running tasks grouped by suspended code location |
| `events` / `log_errors` | busiest event types, warning/error counts |
| `cpu_profile` | top functions of the last CPU profile window |
| `flight_recorder` | recorder samples (default: last 30 minutes) |

Arguments: `markdown=true` returns a markdown rendering instead of JSON;
`recorder_minutes` (1-1440) widens the recorder window; `include_object_census=true`
adds a census of all live Python objects by type, without the objects frozen at the start
(`memory.gc_frozen_objects` counts those) — note that this walks the entire heap and can
stall the server for several seconds on large installations.

Every report is also written to the `profiler` folder inside the server data
directory as `report.json` and `report.md`.

## Interpreting results

- **`event_loop.lag_max_ms` above ~100ms**: something blocks the loop — check
  `cpu_profile.top_functions` for synchronous work (`tsub_s` is time spent in the
  function itself) and `asyncio_tasks.top_by_location` for what was running.
- **A loop watchdog warning at the time of an entry in `garbage_collection.long_pauses`**:
  the garbage collector held the loop, not the code the warning names. A collection of
  generation 2 walks the objects the census counts, so the census shows which types make it
  long.
- **`rss_mb` climbing steadily in the flight recorder**: first check which half grows.
  `rss_file_mb` climbing while `rss_anon_mb` stays flat is file-backed memory (memory-mapped
  database pages, model weights, cached files): reclaimable by the kernel and no evidence of
  heap growth, though mappings that are never released are still worth a look.
  `rss_anon_mb` climbing is heap growth — re-run with the tracemalloc option enabled
  and compare `growth_since_previous_report` between two reports taken some time apart;
  `include_object_census=true` shows which object types accumulate. `rss_shmem_mb` is the
  remaining shared-memory part of RSS. If none of the three grows but `cgroup_reported_mb`
  does, the growth is outside the main process (child processes, page cache of streamed
  files).
- **High `events_per_s`**: something is flooding the event bus — see `events.per_type_top`.
- **Growing `asyncio_tasks`/`tracked_tasks`**: task leak — the locations in
  `asyncio_tasks.top_by_location` show where the leaked tasks are suspended.
- **`ffmpeg_processes` when nothing plays**: orphaned streaming processes.
