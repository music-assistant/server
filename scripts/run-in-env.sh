#!/usr/bin/env bash
# Run a development tool through `uv run`, also from a git worktree.
set -euo pipefail

# A worktree often has no virtualenv of its own, so `uv run` would build an incomplete one there
# (the linters live in the `test` extra, which uv never syncs) and then fail to spawn the tool.
# Use the worktree's own environment once `scripts/setup.sh` has set it up (it then has mypy),
# and the main checkout's environment otherwise. Syncing is disabled: it would override the
# provider pins setup.sh installed (uv only syncs the base dependencies) and re-point the shared
# venv's editable install at the worktree. A tool pinned newer on this branch therefore only
# takes effect once its environment is set up again. Export UV_PROJECT_ENVIRONMENT yourself to
# run against a different environment; this only fills in a default.
git_dir=$(git rev-parse --path-format=absolute --git-dir 2>/dev/null || true)
common_dir=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
if [[ -z "${UV_PROJECT_ENVIRONMENT:-}" && -n "$common_dir" && "$git_dir" != "$common_dir" ]]; then
  venv="$(git rev-parse --show-toplevel)/.venv"
  [[ -x "$venv/bin/mypy" ]] || venv="$(dirname "$common_dir")/.venv"
  if [[ -d "$venv" ]]; then
    export UV_PROJECT_ENVIRONMENT="$venv"
    export UV_NO_SYNC=1
  fi
fi

exec uv run "$@"
