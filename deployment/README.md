# deployment/

> **Status:** [`nous-home/`](nous-home/README.md) is the live deploy path.
> Since 2026-12-10, NOUS runs on the owner's Mac mini, and that directory
> auto-deploys green `develop` there. Everything else in this directory is
> legacy: no workflow or live system consumes it.

## Where the live path is

- [nous-home auto-deploy](nous-home/README.md)
- The nous-home compose file, `config/docker-compose/docker-compose.nous-home.yml`
  (arrives with PR #2436)
- [CI workflows](../.github/workflows/README.md)
- [Agent guidance for this directory](AGENTS.md)

The AWS EKS deployment is retired: the account was suspended. The AWS
infrastructure still in the tree is tracked for removal in GOO-1048.

## What is actually here

| Path | What it is |
| --- | --- |
| `AGENTS.md` | Scope rules for this directory. |
| `nous-home/` | Live auto-deploy to the nous-home Mac mini. See its README. |
| `deploy.sh` | Legacy `kubectl apply` script. It defaults `ENVIRONMENT=staging`, which has no live environment, and applies `kubernetes/...` paths relative to the working directory, which do not exist under `deployment/`. Do not run it against a cluster. |

The legacy `helm/rag-system/` chart and the raw `monitoring/` manifests were removed
in GOO-578 (2026-11-24); git history keeps them.

The earlier README of this directory described `k8s/`, `terraform/{aws,gcp,azure}/`,
`github-actions/`, `helm/monitoring`, `helm/dependencies`, an ELK stack,
blue-green rollout and an SLA. None of those exist here; the claims were removed
rather than carried forward. For Terraform see
[../infrastructure/terraform/README.md](../infrastructure/terraform/README.md).
