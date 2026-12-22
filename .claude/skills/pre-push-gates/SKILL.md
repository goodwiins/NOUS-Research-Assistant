---
name: pre-push-gates
description: Run every blocking CI gate locally against the base branch before pushing a NOUS branch or opening a PR, and check the PR's Linear link. Reports each gate as PASS, FAIL, SKIPPED or NOT RUN.
disable-model-invocation: true
argument-hint: "[--frontend] [--skip-tests]"
---

# Pre-push gates

Extra arguments: $ARGUMENTS

Canonical sources: the root `AGENTS.md` (Quality gates, Pull requests and
Linear) and the header of `scripts/ci/run_local_ci.sh`, which lists every
gate it runs and when. Read the script header if a gate's result is unclear.

## 1. Base

Run from the repository root of the branch's own worktree, never a shared
checkout:

```bash
git fetch origin develop
```

If the fetch fails, stop and report `incomplete: could not fetch
origin/develop`. Never run the gates against an old base.

```bash
git status --short
git log --oneline origin/develop..HEAD
```

If `origin/develop` has moved past the branch's merge base, say so. The gates
compare against the base, so a stale base can hide or invent failures. Do
not rebase or merge without the user's go-ahead.

## 2. Gates

```bash
scripts/ci/run_local_ci.sh --base origin/develop $ARGUMENTS
```

Add `--frontend` yourself when the branch changes anything under
`frontend/`, `packages/`, `src/trigger/`, `tests/trigger/` or
`terminal/src/`, or a shared root file (`package.json`, `pnpm-lock.yaml`,
`pnpm-workspace.yaml`), even if the user did not pass it. CI runs the full
profile for those root files. The script runs the Trigger.dev gates on its
own when those paths change.

When the branch changes `backend/openapi.json` or
`frontend/src/types/generated/`, the script runs `pnpm check:api-types`,
which regenerates `frontend/src/types/generated/api.d.ts` in place. Run
`git status --short -- backend/openapi.json frontend/src/types/generated`
first. If either has uncommitted changes, stop and ask the user before
running the gates, because the check can overwrite them.

The run can take several minutes. Run it in the background and wait for it.

## 3. Read the result

- Report every gate by name as `PASS`, `FAIL`, `SKIPPED` or `NOT RUN`.
- A `SKIPPED` gate (for example the migration-delta probe without
  PostgreSQL) is **not verified**. Never count it as a pass.
- Gates the script cannot replace (CodeQL, Integration, E2E, Golden Replay)
  are `NOT RUN` locally. List them so nobody reads the result as complete.
- The script does not run CI's blocking API breaking-change gate
  (`oasdiff breaking --fail-on ERR`). When `backend/openapi.json` changed
  and `oasdiff` is on `PATH`, run it against the base spec:
  `oasdiff breaking --fail-on ERR <(git show origin/develop:backend/openapi.json) backend/openapi.json`.
  Otherwise report it as `NOT RUN`. A PR labelled `api-breaking-approved`
  skips this gate in CI.
- For each `FAIL`, quote the shortest decisive error line and name the file.
  Do not fix anything unless the user asks.

## 4. Pull request checks

If the branch has an open PR, or is about to get one:

```bash
gh pr view --json number,title,body,headRefName,isDraft
```

- The PR must link its Linear ticket with `Fixes GOO-nnn` (or `Closes` /
  `Resolves`) in the body, one line per ticket, or have the identifier in
  the branch name or title. A bare mention does not link it. Flag a missing
  link.
- A change to `backend/openapi.json` needs the regenerated
  `frontend/src/types/generated/api.d.ts` in the same PR.
- A migration-bearing PR needs a single Alembic head on the combined
  graph, and no other open migration PR. Fetching does not bring
  `origin/develop`'s new revisions into this worktree, so `check_alembic.py`
  here checks the branch alone. List the revisions develop added since the
  merge base:

  ```bash
  base=$(git merge-base origin/develop HEAD)
  git diff --name-only --diff-filter=A "$base" origin/develop -- backend/alembic/versions
  ```

  If this lists any file, the combined graph is unchecked. Report the
  migration check as `incomplete` and ask the user before updating the
  branch onto `origin/develop`; then rerun
  `(cd backend && .venv/bin/python ../scripts/ci/check_alembic.py)`.

## Report

One line per gate, then the PR checks, then one verdict: `ready to push`,
`fix first` (list what), or `incomplete` (list what was not run and why).
