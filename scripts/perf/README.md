# Performance benchmark suite

A repeatable performance benchmark for the Music Assistant server. It boots a
fully hermetic server instance (no network access, no discovery, no real
players), runs a fixed scenario suite against it and emits a single
self-describing JSON report designed to be diffed by a tool or pasted into an
LLM for analysis.

## Running

```shell
# from the repo root, with the repo venv (scripts/setup.sh)
.venv/bin/python scripts/perf/run_benchmark.py --out report.json

# small library / short scenarios (~2 min instead of ~7 min)
.venv/bin/python scripts/perf/run_benchmark.py --quick

# human-readable output
.venv/bin/python scripts/perf/run_benchmark.py --markdown

# regression check: save a baseline once, compare against it later
.venv/bin/python scripts/perf/run_benchmark.py --save-baseline
.venv/bin/python scripts/perf/run_benchmark.py --compare   # exits non-zero on regression
```

Requirements: the `test` extras (`uv pip install -e '.[test]'` — provides
`psutil` and `yappi`), plus `ffmpeg` and `curl` on `PATH`. The suite fails
early with a clear message when anything is missing.

## Statistics query benchmark

Measure statistics endpoint latency against synthetic play-history sizes in an
isolated temporary server:

```shell
.venv/bin/python scripts/perf/statistics_query_benchmark.py \
  --play-counts 10000 100000 --iterations 20
```

The default test library has 1,000 tracks; pass `--full-library` for 10,000.
Each data size is inserted for its own user, and every repeated result is
checked against the first result before timings are reported. Output includes
first-request latency and steady-state median/p95 latency for track/album
rankings, time series, activity, listening time, history and per-item counts.
Statistics results are not cached; SQLite's normal page cache remains enabled.
The data directory is temporary and removed at exit; it never opens or modifies
the user's Music Assistant database.

`--play-counts` accepts up to six sizes, each between 1 and 1,000,000, with a
combined maximum of 2,000,000 rows. `--iterations` accepts 3–100 samples per
mode. Use a few sizes first, then increase them to approximate the target
installation; absolute timings are machine-specific.

## Full-track fingerprint streaming comparison

On a checkout containing the optional `dejavu_analysis` provider and its installed
dependencies:

```shell
.venv/bin/python -m scripts.perf.fingerprint_streaming_benchmark \
  --repeats 3 --seconds 80 --out fingerprint-streaming.json
```

This focused comparison reuses the hermetic server and streaming helpers. Each
run starts a fresh temporary instance on private loopback ports; it never
restarts the running server or reads its data. Uploads are disabled. Unlike the
normal suite's silence, both arms use the same deterministic 60-second synthetic
stereo WAV. Two demo players receive disjoint queues of three tracks each, so
analysis cannot be deduplicated between players.

The default is three alternating off/on pairs (about nine minutes). `--repeats 1`
is a smoke test. The capture lasts 75–120 seconds; normal flow prebuffering may
decode all three tracks per queue before the consumer has heard them. The
enabled arm must persist version-2, gap-free, nonempty full-track results for
**all six** distinct tracks. Missing, partial or outdated results fail the run,
as does output below 90% of the target realtime byte rate. The baseline must
produce no Dejavu results. Actual output-stream activity is observed without
changing production analysis scheduling, timeouts or resource limits.

The JSON contains each run, medians and absolute median deltas for Python CPU,
ffmpeg CPU, peak RSS, event-loop lag and concurrent `players/all` API latency.
Sampling starts before playback setup and ends before reading fingerprint
documents for validation. RSS before playback includes provider imports;
peak growth separates subsequent allocation from that starting footprint.
Library setup/import CPU and network-upload cost are not included. Max loop lag
is sampled every 100 ms, RSS every 200 ms, and API latency roughly every 250 ms;
brief allocation/scheduling spikes can be missed.

These are synthetic, machine-specific measurements, not a guarantee of zero
impact or proof of uninterrupted playback on real hardware. Keep other machine
load and power/thermal conditions comparable. CodSpeed's deterministic
pure-function benchmarks cannot replace this async streaming comparison.

For a **separate** native-allocation investigation, install the optional `memray`
profiling tool and add `--allocation-profile-dir allocations --repeats 1`.
Tracking starts after server boot and includes provider setup, playback and
shutdown. Each arm writes an aggregated Memray capture; inspect it with
`memray flamegraph allocations/0-on.bin` or `FileReader`'s high-watermark records.
Native tracking significantly inflates CPU, RSS and latency; never mix these
results with the uninstrumented performance comparison. The JSON explicitly
marks profiled runs with `allocation_profiled: true`.

## What it measures

The suite runs two passes: pass 1 executes every scenario **unprofiled** for
accurate wall/CPU/RSS numbers; pass 2 boots a fresh server **with yappi** and
repeats the CPU-relevant scenarios to attribute the CPU time to functions
(`yappi_top`, top-15 rows per scenario). Profiling inflates CPU time
significantly, so the two concerns are never mixed.

| Scenario | Metrics | Meaning |
|---|---|---|
| `startup` | `import_*` | wall/CPU/peak-RSS of `import music_assistant.mass` in a fresh interpreter, plus the 10 slowest imports (`python -X importtime`) |
| | `cold_boot_*` | spawn → fully READY on an empty data dir (wall/CPU/RSS) |
| | `warm_boot_*` | same, restarting on the already-populated data dir (the realistic restart case) |
| `initial_sync` | `wall_seconds`, `cpu_seconds`, `peak_rss_mb`, `library_db_mb` | first full sync of the test-provider library (10k tracks, `--quick`: 1k) into an empty database |
| `noop_resync` | `wall_seconds`, `cpu_seconds` | full re-sync when nothing changed — the key sync-efficiency regression metric |
| `api_bench` | per command: `median_ms`, `p95_ms`, `payload_kb`, `items` | websocket API latency/payload for library pages, deep offset, search, players |
| `streaming` | `python_cpu_seconds`, `ffmpeg_cpu_seconds`, `max_loop_lag_ms` | 2 concurrent flow-mode WAV streams consumed at ~realtime for 30s (`--quick`: 12s) |
| `memory` | `rss_*_mb`, `round2_growth_mb` | RSS checkpoints; two identical rounds of heavy listing requests — round 2 must be ~flat, growth there indicates a leak |

All metric keys carry their unit (`_seconds`, `_ms`, `_mb`, `_kb`) and for
every metric a higher value is worse.

## The hermetic server

`perf_server.py` boots a real `MusicAssistant` instance with strict isolation:

- webserver and stream server bound to `127.0.0.1` only
- zeroconf and SSDP discovery replaced by mocks (nothing is announced on the
  LAN, nothing is discovered — real devices can otherwise connect to the test
  instance, which skews every number)
- only an allowlist of builtin providers is loaded; notably **sendspin** is
  stripped before load (it runs its own aiosendspin server with its own mDNS)
  and the network metadata providers (musicbrainz, fanart.tv, ...) are stripped
  so the suite is offline-deterministic
- the library is populated by the `test` provider (generated data, silence
  audio), players are `_demo_player_provider` instances

## Baseline & comparing

**Absolute numbers are machine-specific** — comparisons are only valid between
runs on the same machine (and ideally the same power/thermal state), so no
baseline is committed to the repo. Instead, `--save-baseline` stores the report
as your machine-local baseline in `~/.musicassistant-perf/` (`baseline-full.json`
or `baseline-quick.json`, so the two modes never get mixed up) and a bare
`--compare` checks against it. Passing an explicit path
(`--compare some-report.json`) still works, e.g. to diff two saved reports from
the same machine.

Re-run `--save-baseline` after intentional performance changes to accept the
new numbers as the reference.

`--compare` flags a metric when it exceeds the baseline by more than 15%
(relative), with per-metric overrides and small absolute floors to suppress
noise on near-zero metrics — see `report.py` (`PER_METRIC_REL_THRESHOLDS`,
`ABS_FLOORS`).

### Observed run-to-run variance

Two consecutive full runs on the reference machine (Apple M4 Pro) showed
CPU-seconds metrics within ~3% of each other and latency medians within ~3%.
Wall-clock, p95, RSS (~10%) and loop-lag metrics are noisier (hence their
higher thresholds/floors). Treat single-run differences below ~10% as noise;
for borderline results run the suite twice.

### CI

This suite has no CI job, run it locally. Runner variance on shared
GitHub-hosted runners is far larger than the regressions the timing-based
metrics are meant to catch.
