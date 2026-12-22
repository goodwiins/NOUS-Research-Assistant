# Deployment guidance

## Scope and sources of truth

`nous-home/` is the live deploy path. It auto-deploys green `develop` to the
owner's Mac mini, which runs the Compose project `nous-home`; see
[`nous-home/README.md`](nous-home/README.md). The rest of this directory (the
top-level `deploy.sh`) is retired. Treat it as historical, not as proof of
what is deployed. The AWS EKS path (Argo CD `nous-dev-aws`, `values-aws.yaml`)
is retired too, because the account was suspended (GOO-1044, GOO-1048). Qdrant
is removed; any Qdrant reference left in this tree is dead.

Changing `nous-home/` changes how the live backend is deployed and backed up.
Run its tests (`tests/unit/scripts/test_nous_home_*.py`) and
`shellcheck -x -P SCRIPTDIR deployment/nous-home/*.sh`. Never run
`deploy.sh`, `poll.sh`, `install.sh` or `backup.sh` (it stops Neo4j) against
the Mac mini without the owner's approval; the tests run them only against stubbed `docker`, `gh`,
`curl`, `launchctl` and `ps`. The `ps` stub reads a process's arguments
itself, because sandboxes refuse to run the setuid `/bin/ps` on macOS.

The current CI ownership and retirement notes are in
[`.github/workflows/README.md`](../.github/workflows/README.md).
[`deployment/README.md`](README.md) is current: it names `nous-home/` as the
live path and marks the rest of this directory as legacy.

## Invalid patterns

- Do not call the staging or production values files, the top-level
  `deploy.sh`, or the
  old deployment workflow live without proving a current consumer. Do not revive retired Argo CD paths or infer reachability
  from a filename, a directory tree, or an old README.
- Do not copy or synchronize same-named deployment and infrastructure
  manifests blindly. Trace the workflow, Argo CD application, or other
  concrete consumer first; keep Qdrant references explicitly historical until
  a current consumer proves otherwise.
- Do not turn a lint, render, kubeval, or Helm template result into permission
  to deploy. `kubectl apply`, Argo CD sync, Helm install/upgrade/rollback,
  namespace or infrastructure changes, and secret creation/rotation require
  explicit authorization for the exact target and environment.
- Never put kubeconfig material, secret values, tokens, webhook URLs, or
  rendered secret payloads in a commit, report, command output, or log.

## Required workflow

Before changing a deployment file, read the whole file and identify its
consumer and target environment. Search the workflow/manifests that reference
it, reconcile that evidence with `docs/engineering/gotchas.md` and
`.github/workflows/README.md`, and record whether the path is live, legacy, or
unresolved. Keep validation read-only and keep any later deploy, apply,
rollback, or secret operation as a separately authorized action.

## Verification

For chart or infrastructure changes, run the read-only "Required workflow"
block in [`infrastructure/AGENTS.md`](../infrastructure/AGENTS.md): it lints
and templates `infrastructure/helm/knowledge-graph-analytics` for each
environment overlay and runs the chart render tests. A passing render is
syntax/chart evidence only; it does not establish live reachability, cluster
health, rollout success, or authorization to mutate an environment. If the
required binary or consumer evidence is unavailable, report the check as
`NOT RUN` or unresolved.
