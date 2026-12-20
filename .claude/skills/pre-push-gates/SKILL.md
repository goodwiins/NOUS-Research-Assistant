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
`terminal/src/`, even if the user did not pass it. The script runs the
Trigger.dev gates on its own when those paths change.

The run can take several minutes. Run it in the background and wait for it.

## 3. Read the result

- Report every gate by name as `PASS`, `FAIL`, `SKIPPED` or `NOT RUN`.
- A `SKIPPED` gate (for example the migration-delta probe without
  PostgreSQL) is **not verified**. Never count it as a pass.
- Gates the script cannot replace (CodeQL, Integration, E2E, Golden Replay)
  are `NOT RUN` locally. List them so nobody reads the result as complete.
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
- A migration-bearing PR needs a fresh
  `(cd backend && python ../scripts/ci/check_alembic.py)` on the current
  `origin/develop`, and no other open migration PR.

## Report

One line per gate, then the PR checks, then one verdict: `ready to push`,
`fix first` (list what), or `incomplete` (list what was not run and why).
