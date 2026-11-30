# Operations

Operational runbooks, on-call material, monitoring and observability references.
These documents span deployment generations; use the current engineering
operational notes to identify the target before applying a procedure.

[Documentation home](../README.md) · [Current operational notes](../engineering/gotchas.md)

## Start here

* [AWS on-call commands](aws-on-call.md) (live EKS target)
* [AWS deployment overview](../deployment/aws-overview.md)
* [On-call procedures](on-call-procedures.md) (escalation and incident process; commands reconciled to AWS)
* [Worker monitoring](WORKERS_MONITORING.md)
* [Infrastructure and DNS runbooks](../runbooks/README.md)
* [Deployment references](../deployment/README.md)
* [Chart rollout and migrations](../../infrastructure/helm/knowledge-graph-analytics/README.md)

## Monitoring and observability

The older operations runbook, performance guide and the monitoring and observability collections were moved to the [archived operations guides](../archive/operations/README.md) on 2026-11-29.

Terraform-defined AWS alerting is described in [the Terraform README](../../infrastructure/terraform/README.md); the repository-root `monitoring/` stack is local Compose only.

A runbook or setup report describes its own prerequisites and recorded target.
Confirm configuration and live state before interpreting it as deployed health.
