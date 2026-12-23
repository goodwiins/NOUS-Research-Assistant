# Infrastructure runbooks

Target-specific procedures for AWS lifecycle operations and DNS migration. Confirm the target environment, prerequisites and authorization in each runbook before performing a write. The dated cutover record preserves a specific migration context.

[Documentation home](../README.md) · [Current engineering contracts](../engineering/README.md)

## Documents

| File | Subject |
| --- | --- |
| [2026-09-14-aws-cutover.md](2026-09-14-aws-cutover.md) | Cutover Runbook: DigitalOcean → AWS (dev) |
| [aws-decommission.md](aws-decommission.md) | Decommission Runbook: DigitalOcean (post-AWS cutover) |
| [eks-backup-recovery.md](eks-backup-recovery.md) | EKS backup prerequisites, isolated Neo4j recovery and failure alerts |
| [cloudflare-dns-migration.md](cloudflare-dns-migration.md) | Cloudflare DNS migration for goodwiinz.tech |
| [app-database-role.md](app-database-role.md) | Non-owner application database role: create, grant, switch, verify, roll back (GOO-454) |
| [tenant-row-level-security.md](tenant-row-level-security.md) | Organization row-level security on `documents`: switch on, verify, roll back, exempt paths (GOO-455) |
| [nous-home-backup.md](nous-home-backup.md) | nous-home backups: off-box setup, nightly run, restore check, live restore by hand (GOO-1153) |
