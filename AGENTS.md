# CLAUDE.md

Music Assistant is an async Python music library manager that connects to streaming services and speakers, integrating with Home Assistant.

## Behaviour

- NEVER automatically reply on Github (PR's or Discussions) without explicit consent from the developer.

## Usage policy

Music Assistant streams music to the user's own speakers. It is not a way to download or keep
copies of it, and we do not accept changes that make it one — see the
[Usage Policy](https://github.com/music-assistant/.github/blob/main/USAGE_POLICY.md).

Flag it in review, and never write it yourself, when a change would:

- expose a music service's own audio URL to anything outside the server (an API result, a
  media item, or a route that hands it to a caller)
- decode protected audio outside what the user's own account is entitled to, or keep the
  decoded result rather than only playing it
- call a service's API without throttling, or re-fetch what the cache already holds
- walk a service's catalogue for one user action or background job: requests per album, track
  or page of an artist's discography or a service listing, so the count grows with the
  catalogue. Never build what a service has no endpoint for that way (an artist's tracks from
  all of its albums), and cap catalogue listings (an artist's albums stop at 100 releases per
  request and its tracks at 100 tracks; a listing loads the service's next page only when the
  user scrolls past its end, at most 2 pages per request). Paging through the user's own
  library, through the throttler, is fine
- bypass a throttler, or keep sending requests while a service has asked us to wait
- write decoded audio from a streaming provider to disk
- bypass a subscription tier, regional availability, or a service's stated concurrent-stream
  limit (see `max_concurrent_streams` in `music_assistant/models/music_provider.py`)
- add downloading, exporting, or archiving of provider audio, however it is framed. Only the
  user's own files may be copied, from a provider with `allow_file_download`
  (`mass.streams.get_item_download()`)
- give an analysis worker more than the analysis audio (mono, at most 48 kHz): the stream a
  player gets, anything that names a track, a way to ask the server for audio, or a place to
  keep audio outside memory

Some guards in the codebase exist only for this reason and read as removable if you do not know
that — the readrate pacing on the stream endpoints, the filesystem-only restriction on
background audio analysis, the refusal of a community provider that asks another provider for its
audio, the artist tracks listing that stays empty for a provider without an artist tracks
endpoint, and the link to an analysis worker, which carries mono analysis audio only, names no
track and takes no request from the worker. Leave them in place.
[Rules for providers that stream](https://contributors.music-assistant.io/providers/streaming-rules/)
carries the same rules for provider authors.

## Development Commands

- `scripts/setup.sh` - Initial setup (venv, dependencies, pre-commit hooks). Re-run after pulling latest code.
- `pytest` - Run all tests (add `-n auto --dist loadfile` to run in parallel)
- `pytest --cov music_assistant` - Run all tests with coverage
- `pytest tests/specific_test.py` - Run a specific test file
- `pre-commit run --all-files` - Run all pre-commit hooks
- `python -m music_assistant --log-level debug` - Run server locally (localhost:8095)
- Requires ffmpeg v8.0+ and Python 3.14+ (see `.python-version` for the pinned runtime)

Always run `pre-commit run --all-files` after a code change to ensure the new code adheres to the project standards.

When the developer has the [end-to-end test lab](https://github.com/music-assistant/end-to-end-test-lab), its [`docs/pr-gate.md`](https://github.com/music-assistant/end-to-end-test-lab/blob/main/docs/pr-gate.md) maps the changed files to the lab runs a PR needs.

## Provider Development

Providers are modular: music (sources), player (speakers), metadata (art/lyrics), plugin (extras). See `_demo_*_provider` directories for annotated templates when creating new providers.

Each provider has at least `__init__.py` (logic) and `manifest.json` (metadata/config schema).

Check `helpers/` for reusable utilities before writing new ones.

A recommendation row is off by default (`enabled_by_default=False`). Turning a row on for every user needs the core team's agreement, so a new row from a contribution stays off.

## Code Style

### Comments

Only use comments to explain complex, multi-line blocks of code. Do not comment obvious operations. Inline comments in the code are there to explain code parts that need explaining, keep that in mind yourself when writing code but also respect existing comments from authors - they apparently had a reason to write the comment, dont remove them unless needed.

### Docstring Format

Use Sphinx-style docstrings with `:param:` syntax. For simple functions, a single-line docstring is fine.
Don't explain inner workings of the code in the docstrings (you can use inline comments for that if/when needed). The docstring should provide clarity to the caller of the function/method, not explain how it works technically/internally. Use our preference for multi line docstrings where the first line starts on the next line:

```python
def my_function(param1: str, param2: int, param3: bool = False) -> str:
    """
    Brief one-line description of the function.

    :param param1: Description of what param1 is used for.
    :param param2: Description of what param2 is used for.
    :param param3: Description of what param3 is used for.
    """
```

Do **not** use Google-style (`Args:`) or bullet-style (`- param:`) docstrings.

### File structure
Private methods should be at the bottom of the file, public at the top.

### Naming

Give functions, methods, variables and classes names that say what they do or hold, so a reader does not have to guess.

### README files

The longer explanation of how a controller or a provider works lives in a `README.md` in its folder: its layout, data model, lifecycle and the reasons behind the design, as they are now. It is not a list of methods and not a history of changes.

A change that makes such a README wrong or incomplete updates it in the same PR. A new controller, or a provider whose design needs explaining, comes with one.

## Event loop

The server runs on one event loop, which also feeds audio to the players. Code that holds it for a few hundred milliseconds makes playback stutter, and the loop watchdog logs it.

- A loop over a listing that can grow large (podcast episodes, a library, a long playlist) suspends in every round. An `await` that returns without suspending, such as a cache hit, does not count: add `await asyncio.sleep(0)`. This holds both for an async generator that builds the items and for code that reads all items of one.
- Read a whole async listing with `collect_cooperatively` from `helpers/util.py`, not with `[x async for x in ...]`.
- Blocking I/O and heavy CPU work run in a thread (`asyncio.to_thread`), never in a coroutine.

## Library queries

Playback, browsing and sync share one SQLite connection. A slow query can stall all three.

- Use indexed joins and lookups. Avoid issuing a query per item in a loop.
- For non-trivial queries, check `EXPLAIN QUERY PLAN` and time the query on a realistically
  sized library.
- If `IN (SELECT ...)` scans a large list for each row, try `EXISTS (SELECT 1 ...)` on an
  indexed key that links the two tables. Compare timings before choosing.

## Data changes need migrations

Config entries and database rows are live user data. A renamed key, a changed type, a value that
moves scope, a dropped column. None of it fails a test and none of it hurts a new install. It only
breaks the installs that already hold data, and table creation code never repairs those.

So when a change touches stored data, do not decide alone and do not leave it for the PR. Ask the
developer in the session with an AskUserQuestion popup, along the lines of "the code we touch needs
a migration, how do you want to handle it?", before treating the work as done.

A migration step runs once, against data written by a version you cannot inspect. Make it
idempotent, let it survive missing and half-written values, and never let it raise. A failed
library migration resets the database and costs the user a full rescan.

## Branching and PRs

- All PRs target `dev` (primary development branch). `stable` is for production releases.
- PRs labeled `bugfix` + `backport-to-stable` are automatically backported to `stable` — use only for bugs also present in `stable`.
- Tick the `noteworthy-change` box in the PR template for a change users would want to read about in the release blog post. CI applies the label.
- Backporting a **schema change** permanently diverges `DB_SCHEMA_VERSION` between the branches and needs an extra dev-side guard migration; see `music_assistant/controllers/music/README.md`.

## Debugging

MA stores its data in `$HOME/.musicassistant/`. When debugging locally:

- **Logs:** `$HOME/.musicassistant/musicassistant.log` (current), `musicassistant.log.1`, `.log.2`, etc. for older rotated logs.
- **Database:** `$HOME/.musicassistant/library.db` — query via `sqlite3`. **Only execute SELECT queries** — never write to a live database.

### Provider Mappings

Every `MediaItem` (track, album, artist, playlist) has a `provider_mappings` attribute containing the exact mappings of the item on (each) provider. For a MediaItem that comes from a musicprovider directly, this will usually contain one single ID-mapping (although it is possible that a provider has multiple mappings). For library items, this will contain all mappings of all providers connected to the item.

The ProviderMapping has this structure:

- `item_id` (str): The music provider's item ID (e.g., `"spotify--track123"`)
- `provider_domain` (str): The musicprovider's domain (e.g., `"spotify"`, `"apple_music"`, `"tidal"`)
- `provider_instance` (str): The provider instance ID (to handle multiple instances of the same provider).
- some more details such as the quality (relevant in case of album or track)

**Important patterns:**

- A media item itself also has an item_id and provider attribute. For an item that comes straight from the musicprovider itself (so not from the MA library) the provider attribute will be set to the instance_id of that provider.
- Library items are identified by `item.provider == "library"` where `item.item_id` is the library DB ID
- `item.provider == "library"` only says the item has a row in the database, not that it is in the user's library: the album and artists of a library track get a row too. Whether an item is in the library is the `in_library` flag on its provider mappings (and a liked item counts as in the library)
- `provider_domain='library'` **never exists** in provider_mappings — library items don't have mappings to themselves
- To resolve a provider item to its library equivalent, use: `await mass.music.<mediatype>.get_library_item_by_prov_id(item_id, provider_instance_id_or_domain)`
- Never assume you can use `mapping.item_id` directly as a library DB ID — always use the resolution method above
