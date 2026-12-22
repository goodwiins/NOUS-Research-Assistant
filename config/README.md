# config/

Application and deployment configuration that is not Helm or Terraform.

- `docker-compose/` holds the Compose targets (`docker-compose.yml`,
  `.development.yml`, `.ci.yml`, `.prod.yml`, plus azure, observability,
  security, services, staging and websocket variants) and the auth-proxy
  config and entrypoint script they use. The root `docker-compose.yml`,
  `docker-compose.development.yml`, `docker-compose.ci.yml` and
  `docker-compose.prod.yml` are symlinks into this directory.
  For the base stack, run `docker compose build` from the repository root
  with Compose v2.20 or later. The root `compose.yaml` includes the canonical
  file so Docker resolves build and bind paths from `config/docker-compose/`.
  When passing an explicit file, use
  `docker compose -f config/docker-compose/docker-compose.yml build`.
  The root symlink needs `--project-directory config/docker-compose` with
  `-f docker-compose.yml` to resolve those paths from the same directory.
- `environments/` holds the environment templates `.env.example`,
  `.env.azure` and `.env.prod` (hidden files; look with `ls -A`). They
  are templates; never commit real credentials.
- `security/monitoring-security.yml` is monitoring-related security
  configuration.
- `goodflows.config.json`, `obsidian-mcp-config.json`, `opencode.json` and
  `package.next.json` are tool and editor configuration files.
  `obsidian-mcp-config.json` reads the vault path from `OBSIDIAN_VAULT_PATH`.

A file being tracked here does not mean its environment is live. Only the
`dev` deployment is live; see [`docs/engineering/gotchas.md`](../docs/engineering/gotchas.md).
Editing rules are in [`AGENTS.md`](AGENTS.md).
