# PR Review Standards

## Philosophy

Comment only where you're confident there's a real issue — if you're uncertain whether something is a problem, don't raise it. Actionable feedback, not observations. One sentence where one sentence does the job. On documentation or user-facing text, flag wording only when it's genuinely confusing or could mislead someone into an error.

## What to review

Correctness and bugs, blocking IO in async code, security, performance, test coverage, docs the change makes wrong, and consistency with the surrounding code. `AGENTS.md` holds the project standards — deviations from it are at least `[PROBLEM]`.

## Linked issues

If the PR references an issue, read it before reviewing the diff. Then judge two things: whether the change actually resolves the reported problem, and whether it does so in the most elegant way available. A fix that works but patches a symptom, sits at the wrong layer, or adds a special case where the existing design already had a seam for it is a `[PROBLEM]` — say which approach would be cleaner and why. A change that leaves part of the issue unaddressed, or addresses something else entirely, is `[CRITICAL]`.

## Reuse over reimplementation

Check whether `music_assistant/helpers/` already covers what new code does; providers are expected to use the shared helpers rather than reimplement. A music provider parsing PLS itself instead of calling `parse_pls` from `music_assistant.helpers.playlists` is a `[PROBLEM]`.

## Event loop

A loop over a listing that can grow large (podcast episodes, a library, a long playlist) with no suspending `await` in its body is a `[PROBLEM]`, whether it builds the items in an async generator or reads all items of one. An `await` that returns without suspending, such as a cache hit, does not count. The fix is `await asyncio.sleep(0)` per item, or `collect_cooperatively` from `music_assistant/helpers/util.py` to read a whole listing. The event loop section in `AGENTS.md` has the rule.

## README files

Controllers and several providers keep their architecture in a `README.md` next to the code. When a change touches such a folder, read its README: one that the change makes wrong or incomplete is a `[PROBLEM]`, and so is a new controller without one.

## Requests to music services

A change that walks a music service's catalogue for one user action or background job, with requests per album, track or page of an artist's discography or a service listing so the count grows with the catalogue, is `[CRITICAL]`. The same goes for building what a service has no endpoint for that way (an artist's tracks from all of its albums), a catalogue listing without a cap, and bypassing a throttler or sending requests while a service has asked us to wait. Paging through the user's own library, through the throttler, is fine. A provider without the endpoint does not offer the feature: `ProviderFeature.ARTIST_TRACKS` and `ProviderFeature.ARTIST_TOPTRACKS` are separate features. The usage policy in `AGENTS.md` has the rule.

## New providers

When the PR adds files under `music_assistant/providers/`, the matching demo provider is the ground truth — it's the annotated template that encodes the required structure, lifecycle and config schema:

| Provider type | Reference |
|---|---|
| Music source | `music_assistant/providers/_demo_music_provider` |
| Player | `music_assistant/providers/_demo_player_provider` |
| Plugin | `music_assistant/providers/_demo_plugin_provider` |
| Audio analysis | `music_assistant/providers/_demo_audio_analysis_provider` |

Read the demo provider alongside the new one, then flag deviations from its requirements and patterns as `[PROBLEM]` or `[CRITICAL]` depending on what breaks. Provider icons (`icon.svg`) are capped at 5KB — anything larger is `[CRITICAL]`.

## Don't duplicate CI

Reviews are requested only once `lint` and `test` have passed on the commit under review, so formatting, lint, test failures and missing dependencies are already settled — don't flag them. `.pre-commit-config.yaml` and `.github/workflows/test.yml` are the authority on that class of problem. Spend the review on what CI can't see.

## PR title

A functional description of the change, with no conventional-commit prefix (`feat:`, `fix:`, `refactor:`, `chore:`, ...) — labels do the categorizing. A prefixed title is a `[PROBLEM]`.

## Existing review comments

Flag earlier review comments on the PR that haven't been addressed.

## Severity

- `[CRITICAL]` — must fix before merge: bugs, security issues, broken functionality
- `[PROBLEM]` — should fix: bad patterns, missing tests, standards deviations
- `[SUGGESTION]` — optional: minor refactors, nice-to-haves

## Output

Post an inline comment on GitHub for every `[CRITICAL]` and `[PROBLEM]`. Do not post `[SUGGESTION]` items, and don't comment on what's already fine.

Each comment carries its severity, states the problem in a sentence, says why it matters when that isn't self-evident, and gives a concrete fix or snippet.
