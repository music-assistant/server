# What does this implement/fix?

<!-- Quick description and explanation of changes. -->

**Related issue (if applicable):**

<!--
Bugfix: link the issue it fixes.
New feature or enhancement: link the project board item (music-assistant/backlog#123)
or the feature request (https://github.com/orgs/music-assistant/discussions/123) it is for.
First contribution? We need that link before we review it.
-->

- related issue <link to issue>

## Types of changes

<!--
Tick exactly one type box. CI (.github/workflows/pr-labels.yaml) derives
the label from the ticked box and applies it automatically; the
release-notes generator uses that same label to slot this change
into the next release notes.
-->

- [ ] Bugfix (non-breaking change which fixes an issue) — `bugfix`
- [ ] New feature (non-breaking change which adds functionality) — `new-feature`
- [ ] Enhancement to an existing feature — `enhancement`
- [ ] New music/player/metadata/plugin provider — `new-provider`
- [ ] Breaking change (fix or feature that would cause existing functionality to not work as expected) — `breaking-change`
- [ ] Refactor (no behaviour change) — `refactor`
- [ ] Documentation only — `documentation`
- [ ] Maintenance / chore — `maintenance`
- [ ] CI / workflow change — `ci`
- [ ] Dependencies bump — `dependencies`

<!--
Optional, on top of the box above. Tick it when users would want to
read about this change in the release blog post.
-->

- [ ] Worth a mention in the release blog post — `noteworthy-change`

## Checklist

- [ ] The code change is tested and works locally.
- [ ] `pre-commit run --all-files` passes.
- [ ] `pytest` passes, and tests have been added/updated under `tests/` where applicable.
- [ ] For changes to shared models, the companion PR in `music-assistant/models` is linked.
- [ ] For changes affecting the UI, the companion PR in `music-assistant/frontend` is linked.
- [ ] I have read and complied with the project's [AI Policy](https://github.com/music-assistant/.github/blob/main/AI_POLICY.md) for any AI-assisted contributions.
- [ ] If this is my first contribution and not a bugfix: I have reviewed at least 2 other pull requests in this repository.
- [ ] I have [raised a PR against the documentation repository](https://github.com/music-assistant/music-assistant.io/blob/main/CONTRIBUTING.md) targeting the main or beta branch as appropriate.
