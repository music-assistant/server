# Release Workflow Guide

The server release workflows publish one verified source commit as an immutable GitHub
release and an exact multi-architecture GHCR image before changing any rolling channel.
The server package is attached to GitHub releases only; it is not published to PyPI.

## Release channels

| Channel | Source branch | Version format | GitHub release |
|---|---|---|---|
| Stable | `stable`; `X.Y.0` from `rc` | `X.Y.Z` | Release |
| RC | `rc` | `X.Y.ZrcN` | Prerelease |
| Beta | `dev` | `X.Y.ZbN` | Prerelease |
| Nightly | `dev` | `X.Y.Z.devN` | Prerelease |

Auto-release checks out the channel branch explicitly and captures its full commit SHA.
That `source_sha` is passed to the reusable release workflow and remains the source for
tests, release notes, package contents, the Git tag, the exact container image, and
frontend-version extraction even if the branch advances during the run. The tests and the
image use the base image pinned by `ARG BASE_IMAGE_VERSION` in the `Dockerfile` of
`source_sha`, so a new base image reaches `rc` and `stable` together with the code that
needs it.

Automatic versions come from Git tags, not release records. The workflow validates the
previous channel tag's relationship to `source_sha` and counts its Git commit range.
Deleted release records therefore cannot make a tag/version reusable. Stable automatic
releases continue to increment the patch component only; a stable `X.Y.0` is dispatched
via the Create Release workflow (see [Branches and the RC window](#branches-and-the-rc-window)).
Nightlies require at least two commits after the previous nightly tag.

## Branches and the RC window

`dev` carries the next minor version. `stable` carries only the released stable line: its
`X.Y.Z` patch releases, fed by the backport-to-stable workflow. `rc` only exists during an
RC window: it carries the release candidates and only ever moves by a fast-forward to a
`dev` commit.

1. **RC1:** create `rc` at the `dev` commit to release
   (`git push origin <dev sha>:refs/heads/rc`), then run **Auto Release** with channel `rc`.
   Every later RC fast-forwards `rc` the same way before its Auto Release run.
2. **Stable patches** of the current line come from `stable` as usual, also during the RC
   window.
3. **`X.Y.0`:** run **Create Release** with channel `stable` and version `X.Y.0`. It builds
   from `rc` and releases exactly the commit of the newest `X.Y.0rcN` tag, then moves
   `stable` to that commit once the release is published. It fails without an `X.Y.0rcN`
   tag, and while `stable` holds commits after its latest stable tag that no release
   shipped, because moving `stable` would drop them.
4. **After `X.Y.0`:** once `stable` has moved, delete `rc` (`git push origin --delete rc`).
   The next RC1 creates it again.

## Base image rebuilds

The base image (`Dockerfile.base`) brings Python and the Debian packages of every release.
A change to `Dockerfile.base` itself (a new FFmpeg, shairport-sync, Snapcast or go-librespot
version, or packages) goes into `dev` as the next minor version, `X.(Y+1).0`, built by hand
with **Build base image**, and the pin of `dev` moves to it. The weekly refresh only makes
patch versions, so a stable line only ever receives Python and Debian updates.

**Refresh base images** runs every Sunday at 22:00 UTC, and on a manual dispatch:

1. It reads `ARG BASE_IMAGE_VERSION` from the `Dockerfile` on `dev` and on the next stable
   patch release: its `backport/<next patch>` branch when that exists, otherwise `stable`.
   It rebuilds a pinned version when its Python is behind the newest
   `python:<.python-version>-slim-trixie` or a Debian package in it has an update.
2. **Build base image** builds it from the branch that pins it, as the next patch of its
   `X.Y`. A version that `dev` and the stable side both pin is built once, from the stable
   side.
3. For `dev`, the musicassistant-bot opens a pull request that changes only that pin, and
   closes its previous one. Its tests run on the new base image; once they pass, the
   auto-merge workflow merges it through the merge queue.
4. For `stable`, the musicassistant-bot commits the pin change to `backport/<next patch>`
   and opens or updates its `[Backport to stable]` pull request. The pin is tested with the
   other backports there and reaches `stable` with that patch release; nothing goes into
   `stable` by itself.

`rc` gets no pull request: it takes the pin of `dev` when an RC creates or fast-forwards it.

A base image version is never overwritten: **Build base image** refuses one that exists,
and only its manual runs move `latest`. To roll back on `dev`, revert the bump pull request
or set the pin back to the previous version; for `stable`, drop or revert the pin commit on
the backport branch before the patch release. `gh workflow disable refresh-base-images.yml`
pauses the weekly run.

## Publishing sequence

Only one release workflow runs at a time, and queued runs are never cancelled.

1. Resolve the channel branch and exact `source_sha`, which must continue from the
   previous release of its channel.
2. Require the repository's immutable-release setting using a short-lived GitHub App
   token with Administration read access.
3. If the version is not already published, run the full test workflow against
   `source_sha`.
4. Record which providers are new in the release line (`new-providers`: those the newest
   stable release of an earlier line lacks; the Marketplace suggests them, and a failure
   only leaves that list empty). Build the source distribution, then provision the app
   secrets and build the wheel, or recover the exact two verified assets from a matching
   draft. `verify-app-secrets` then requires the secrets bundle in the wheel and its
   absence from the source distribution; a draft that fails this check needs its assets
   deleted to be rebuilt.
5. Create an annotated exact tag with `github-actions[bot]`, then create or update only a
   draft whose version, tag, and target SHA match. Replace incomplete draft assets, then
   verify both asset names, sizes, upload state, and SHA-256 digests.
6. Build and push only `ghcr.io/music-assistant/server:$VERSION`. The image index must
   contain `linux/amd64` and `linux/arm64`, identify `source_sha` and the wheel digest,
   and produce one captured OCI digest. An existing exact tag is verified and never
   overwritten. When the source flags unsupported installations
   (`music_assistant/helpers/build_info.py`), the `linux/amd64` image is then run without
   starting the server, and `verify-build-info` requires that it reports the official
   build of this version, `source_sha` and wheel digest; otherwise every install of the
   release would show the unsupported installation warning.
7. Revalidate the draft, recheck the immutable-release setting, and publish once.
8. Require an immutable release, the tag at `source_sha`, matching release assets,
   successful release and asset attestations, and the same exact OCI digest. A stable
   `X.Y.0` then moves `stable` to `source_sha`, unless `stable` moved since step 1.
9. Promote that digest without rebuilding to the channel aliases:
   - Stable: `X.Y`, `X`, `stable`, `latest`
   - RC and beta: `beta`
   - Nightly: `nightly`
   Each alias's current amd64 and arm64 image labels are checked independently. An alias
   that already points to a newer release is never moved backward.
10. Deterministically update the matching Home Assistant add-on, then dispatch the
    frontend version from `source_sha` to `app.music-assistant.io`.

The exact image tag is already the full version (`X.Y.Z`, `X.Y.ZbN`, `X.Y.ZrcN`, or
`X.Y.Z.devN`). Rolling aliases are never pushed before the immutable release verifies.
Normal channel releases are forward-only. This workflow does not define a legacy-branch
backport process for publishing an older version after a newer channel release.

## Discord announcement

Once the add-on is updated, the run that published a stable, beta or RC release announces it
on Discord: stable releases in #announcements, betas and RCs in #beta with a ping for the beta
testers. Nightlies are never announced. `scripts/release_announcement.py` builds the message
from fixed texts and the published release notes. A stable `X.Y.0` links its blog post, and
every RC the draft of that post on the beta website. With Claude credentials (the
`ANTHROPIC_API_KEY` secret), Claude writes the highlights of a beta and a one-sentence summary
of a stable patch or later RC; without them, or when its answer breaks the rules the script
checks, the fixed texts are used. A failed announcement leaves a warning and never fails the
release. **Re-run failed jobs** still announces a release whose add-on update failed, while a
new run for an already published release does not announce it again. To preview a message,
which asks Claude when its credentials are in the environment, run
`python3 -m scripts.release_announcement --version <version> --channel <channel> --notes-file <notes.md> --dry-run`.

## Starting a release

The scheduled workflow checks nightly releases automatically. For a manual version:

1. Run **Auto Release** from the `dev` branch.
2. Select `stable`, `rc`, `beta`, or `nightly`.
3. Add important notes when needed.

Auto-release calculates the next version and invokes **Create Release** with its captured
source SHA. **Create Release** can also be dispatched directly with an explicit version;
for direct runs it resolves and freezes the current channel branch head itself (for a
stable `X.Y.0`: the commit of its newest RC) unless you pass `source_sha` to recover an
exact draft or published release source.

Always dispatch **Auto Release** and **Create Release** from `dev`, also for stable and
RC releases. The workflows check out their release tooling (version calculation, release
notes, add-on updates) from the ref they run on, while the channel picks the branch that
gets released. A run from `stable` would release stable with stable's copy of the tooling,
which can lag behind dev, so both workflows fail early when started from any other ref.

Do not create or publish a GitHub release manually. A draft created outside the workflow
is accepted only when its exact tag name and target SHA match; conflicting tags,
published mutable releases, and mismatched drafts fail closed.

## Community catalog channels

A server reads the community catalog index of its own channel from
`https://catalog.music-assistant.io/v1/<channel>.json`: nightlies read `nightly`, betas and
RCs read `beta`, and a stable release reads `X.Y`. The registry
(`music-assistant/community-catalog`) builds an index for each channel in its
`channels.json` and lists only provider versions that passed the checks in that channel's
server image. Without the index of its channel, a stable release offers no catalog
providers in the Marketplace, and a refresh reports that the catalog could not be reached.
Each step below is a pull request on the registry; how to add a channel, change its image,
or freeze it is in the registry's `MAINTAINING.md`, section **Channels**.

For every new minor version `X.Y`:

1. **First beta of `X.Y` published:** add the stable `X.Y` channel with the image
   `ghcr.io/music-assistant/server:beta`. The registry's daily **Releases** workflow checks
   the provider versions on the new channel; dispatch it to start right away. A pull
   request on `dev` that moves a provider out of the server needs this channel once
   `X.(Y-1).0` is out (`scripts/check_moved_providers.py`), so it waits until the channel
   is added. The daily **Moved providers** workflow lists such a provider in its issue once
   the new channel offers it.
2. **Before the stable release:** open `https://catalog.music-assistant.io/v1/X.Y.json`
   (for example `v1/2.11.json`) and `v1/beta.json`; until now both channels run in the beta
   image. Release `X.Y.0` only when `v1/X.Y.json` loads, its `channel` is `X.Y`, and
   every provider with a `latest` version in `v1/beta.json` has one there too.
3. **After the stable release:** once `ghcr.io/music-assistant/server:X.Y` exists, set the
   image of the stable `X.Y` channel to it.
4. **Stable release of the next minor version:** mark the stable `X.Y` channel `frozen`
   (2.11 is frozen when 2.12.0 is out). Its versions are no longer checked, while blocks
   and withdrawals still reach its index.

## Marketplace suggestions

Two rows of the Marketplace come from lists the team keeps by hand in
`music_assistant/constants.py`: `CATALOG_POPULAR` ("Popular") and `CATALOG_PAIRINGS`
("Goes well with what you have"). Before the first beta of every minor version, check that
they still fit: what users set up most today, and what a new provider pairs well with. A
change is a normal pull request on `dev`. The "New in X.Y" row needs no step: the release
build writes it.

## Authentication

Same-repository tags, releases, assets, attestations, and GHCR writes use the job's
built-in `GITHUB_TOKEN` and `github-actions[bot]`.

Administrative and cross-repository work uses a fresh installation token in each job
from the private `music-assistant-bot` GitHub App. Tokens are never passed between jobs
and are restricted to one repository and the permission needed by that job.

The server repository must define:

- Repository variable `MUSIC_ASSISTANT_BOT_CLIENT_ID`
- Repository secret `MUSIC_ASSISTANT_BOT_PRIVATE_KEY`

The App installation must include these selected repositories:

| Repository | Token permission used by this workflow |
|---|---|
| `music-assistant/server` | Administration: read; Contents and Workflows: write (moving `stable`) |
| `music-assistant/appvars` | Contents: read |
| `music-assistant/home-assistant-addon` | Contents: write |
| `music-assistant/app.music-assistant.io` | Contents: write |

The App itself must be approved for Administration read and Contents write. Each minted
token is downscoped from those installation permissions. The workflow verifies that the
token's App slug is `musicassistant-bot` and its installation ID is `146062122`.

## Recovery

Rerun the failed workflow with the same version and `source_sha`.

If you need to resume an exact draft or published release after the branch has advanced,
reuse the workflow-created source SHA from the matching tag or draft target commit:

```bash
gh workflow run release.yml --ref dev -f version=2.10.0.dev2026072510 -f channel=nightly -f source_sha=a087405a28d2c0991803dbd9c037dc76fd05a631
```

Use the exact commit recorded by the workflow-created tag or draft. There is no moving
branch recovery path.

- **Before publication:** The matching draft remains mutable. Complete assets are
  downloaded and reused byte-for-byte; incomplete assets are replaced. If the exact
  image already exists, its source, wheel digest, platforms, OCI digest, and official
  build info must match, otherwise the rerun stops without overwriting it, so a build info
  failure needs its fix released under a new version. Run-scoped build artifacts remain
  available to GitHub's **Re-run failed jobs** path. A crash after exact tag creation but
  before draft creation can resume only when the annotated tag has the workflow's exact
  source marker and `github-actions[bot]` identity.
- **After publication:** Tests, package builds, draft mutation, and publication are
  skipped. The immutable release, assets, attestations, tag, and exact image are verified
  again, then rolling aliases and downstream updates resume. If a newer release already
  superseded this version, verification still runs but older downstream state is not
  restored.

An immutable release with incorrect contents cannot be repaired. Publish a new version
that supersedes it. A published mutable release is also never adopted by this workflow.

The add-on changelog update removes duplicate entries for the same version, prepends one
canonical entry using the GitHub publication date, and retains three distinct releases.
It links the server pull request numbers, which Home Assistant's update dialog leaves as
plain text. A stable `X.Y.0` with a release blog post gets only its important notes and
breaking changes, followed by links to the blog post and the full release notes; without
a blog post it gets the full notes. The add-on repository's default branch is resolved
through GitHub, and non-fast-forward updates retry a bounded pull/rebase/push sequence.

The `music_assistant_dev` add-on is not updated by a release. It has no prebuilt image:
the Supervisor builds it locally from `ghcr.io/music-assistant/server:dev`, which the
Development image workflow (`dev-image.yml`) builds on the new nightly after a release
run. Once that workflow has pushed and verified `:dev`, it sets the add-on to the
nightly's version, which offers installed add-ons the rebuild that picks up the new image
and the current wrapper files. A release run that brings no new nightly leaves `:dev`
and the add-on as they are. The add-on gets no changelog entry, because it runs whichever
source branch the user configured rather than the published release.

Frontend recovery reads the target repository's `channels.json` first. Equal or newer
frontend state suppresses the dispatch; an older state receives a payload containing a
stable `server@$VERSION` idempotency key, channel, frontend and server versions, source
SHA, and image digest. The receiver does not yet persist the idempotency key itself, so
an immediate rerun while the first dispatch is still in flight can enqueue a replacement;
the receiver's per-channel concurrency cancels the older in-flight run.

## Rollout

Perform rollout in this order:

1. Merge the support hardening PR for existing `music-assistant-bot` token usage.
2. Add/approve the App's Administration read and Contents write permissions and the four
   selected repositories above.
3. Merge the server release-workflow PR.
4. Enable immutable releases for `music-assistant/server`.
5. Run a unique nightly canary and verify its release, two assets, exact multi-arch image,
   rolling `nightly` alias, add-on update, and frontend dispatch.

Keep the immutable-release setting disabled until the server PR has merged. Enabling it
against the previous publish-first workflow can strand incomplete public releases.
