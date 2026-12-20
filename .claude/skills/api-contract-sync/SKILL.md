---
name: api-contract-sync
description: Regenerate and verify backend/openapi.json and the frontend generated API types after any change to FastAPI routes, request/response models or Pydantic schemas under backend/src. Use after editing backend/src/api/**, schema or enum modules that routes expose, or when CI's openapi-contract job fails on schema drift.
---

# API contract sync

The backend OpenAPI schema and the frontend's generated types are both
committed. CI's `openapi-contract` job fails when either one drifts from the
code. Canonical reference: `docs/engineering/api-contracts.md` (read it if a
step below fails or the breaking-change check is involved).

Run every command from the repository root, in this order.

1. Rebuild the backend schema. It needs no database, Redis or network:

   ```bash
   backend/.venv/bin/python scripts/ci/generate_openapi.py
   ```

2. Rebuild the frontend types from that schema:

   ```bash
   pnpm --dir frontend generate:api-types
   ```

3. Confirm the schema is current:

   ```bash
   backend/.venv/bin/python scripts/ci/generate_openapi.py --check
   ```

4. Show what changed against the PR base and review it. Diffing the working
   tree against the merge base includes committed, staged and unstaged
   changes, so a schema change committed earlier on the branch is not missed:

   ```bash
   git fetch origin develop
   base=$(git merge-base origin/develop HEAD)
   git diff --stat "$base" -- backend/openapi.json frontend/src/types/generated/api.d.ts
   git diff "$base" -- backend/openapi.json
   ```

## Review the diff

- Every change in `backend/openapi.json` must come from the route or schema
  change at hand. Unrelated changes mean the local tree is stale or another
  change leaked in: stop and report them.
- A removed path, a removed or renamed field, or a field that became required
  is a breaking change. CI's oasdiff step blocks ERR-level breaking changes
  unless the PR carries the `api-breaking-approved` label. Say so in the
  summary, and check that frontend callers of that endpoint still
  type-check:

  ```bash
  pnpm --dir frontend type-check
  ```

- Commit both generated files together with the change that caused them.
  Never hand-edit either generated file.

## Report

End with: which endpoints or schemas changed, whether any change is breaking,
and the result of steps 3 and the type check.
