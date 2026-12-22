# Monitoring Stack Setup Guide

> **Scope:** this directory is the **local Docker Compose monitoring stack**
> (`docker-compose.monitoring.yml`). It is not deployed to the AWS cluster by
> Argo CD (checked 2026-10-17). Live AWS alerting is defined in
> [`infrastructure/terraform/monitoring.tf`](../infrastructure/terraform/monitoring.tf)
> (CloudWatch alarms and an SNS topic); see
> [`infrastructure/terraform/README.md`](../infrastructure/terraform/README.md).

## Security-First Setup

This monitoring stack requires proper credential management to ensure security. Follow these steps carefully.

### Prerequisites

- Docker and Docker Compose installed
- OpenSSL (for generating secure passwords)

### Initial Setup

1. **Create your environment file**:
   ```bash
   cp .env.example .env
   ```

2. **Generate secure passwords**:
   ```bash
   # Generate a strong password for Grafana admin
   openssl rand -base64 32

   # Generate a strong secret key for Grafana
   openssl rand -base64 32

   # Generate a strong password for Redis
   openssl rand -base64 32
   ```

3. **Edit the .env file** and replace all `CHANGE_ME_IMMEDIATELY` values with the generated passwords:
   ```bash
   nano .env  # or use your preferred editor
   ```

   **CRITICAL**: Update these variables at minimum:
   - `GRAFANA_ADMIN_PASSWORD`
   - `GRAFANA_SECRET_KEY`
   - `REDIS_PASSWORD`

4. **Verify .env is in .gitignore**:
   ```bash
   cat .gitignore | grep "^.env$"
   ```
   The `.env` file should NEVER be committed to version control.

### Starting the Stack

```bash
# Start all services
docker-compose -f docker-compose.monitoring.yml up -d

# Check service health
docker-compose -f docker-compose.monitoring.yml ps

# View logs
docker-compose -f docker-compose.monitoring.yml logs -f
```

### Accessing Services

Grafana, Prometheus, and Jaeger bind to the local host only. For remote access, use an
authenticated tunnel to the host instead of publishing their ports.

- **Grafana**: http://localhost:3001
  - Username: Value from `GRAFANA_ADMIN_USER` (default: admin)
  - Password: Value from `GRAFANA_ADMIN_PASSWORD`

- **Prometheus**: http://localhost:9090 (administrative TSDB API disabled)
- **Jaeger UI**: http://localhost:16686
- **AlertManager**: http://localhost:9093

### Scraping the NOUS backend

The backend serves `GET /metrics` (Prometheus text format) only to a caller
that sends `Authorization: Bearer <METRICS_BEARER_TOKEN>`. While the token is
unset, or shorter than 32 characters, the route answers 404. A wrong or missing
token, or a user's login token, gets 401. The code is
`backend/src/observability/metrics_endpoint.py`.

The `rag-backend` job in `prometheus.yml` scrapes `backend:8000/metrics` and
reads the token from `monitoring/secrets/metrics_bearer_token`. To scrape the
live nous-home backend from this stack:

1. Generate a token: `openssl rand -hex 32`.
2. Add `METRICS_BEARER_TOKEN=<token>` to `~/nous/.env.nous-home`, then let the
   next deploy restart the backend, or restart it by hand.
3. Write the same token to `monitoring/secrets/metrics_bearer_token` and run
   `chmod 600` on it. Git ignores `monitoring/secrets/`.
4. Check that `TRUSTED_HOSTS` in the env file lists `backend`; the
   `.env.nous-home.example` default does. Without it the backend answers 400.
5. Start Prometheus in the nous-home Docker context with the network overlay:

   ```bash
   docker --context colima-nous-home compose \
     -f monitoring/docker-compose.monitoring.yml \
     -f monitoring/docker-compose.nous-home-scrape.yml up -d prometheus
   ```

   The overlay joins Prometheus to the `nous-home_default` network and adds no
   service. Nothing in the live deployment starts Prometheus.

Check one scrape from the Mac mini with
`curl -fsS -H "Authorization: Bearer $(cat monitoring/secrets/metrics_bearer_token)" http://127.0.0.1:8000/metrics | head`.

Limits:

- The scrape covers the API process only. Celery worker and beat metrics are
  not served.
- The API runs one gunicorn worker (`GUNICORN_WORKERS=1`). With more workers,
  each scrape would read whichever worker answered, because the route is not in
  Prometheus multiprocess mode.
- `rule_files` in `prometheus.yml` does not match the mounted rule directory,
  so this stack loads no alert or recording rules yet. Many of the rules also
  read series the backend does not emit. GOO-813 tracks both.

### Security Checklist

- [ ] `.env` file created with secure passwords
- [ ] All `CHANGE_ME_IMMEDIATELY` values replaced
- [ ] `.env` file is NOT committed to git
- [ ] Grafana admin password is strong (minimum 32 characters recommended)
- [ ] Redis password is configured
- [ ] File permissions on `.env` are restrictive: `chmod 600 .env`

### Optional Alert Configuration

Configure alert notifications by adding these to your `.env`:

**Slack Alerts**:
```bash
ALERTMANAGER_SLACK_WEBHOOK_URL=https://hooks.slack.com/services/YOUR/WEBHOOK/URL
ALERTMANAGER_SLACK_CHANNEL=#alerts
```

**Email Alerts**:
```bash
ALERTMANAGER_SMTP_FROM=alerts@yourdomain.com
ALERTMANAGER_SMTP_SMARTHOST=smtp.gmail.com:587
ALERTMANAGER_SMTP_AUTH_USERNAME=your-email@gmail.com
ALERTMANAGER_SMTP_AUTH_PASSWORD=your-app-password
```

**PagerDuty**:
```bash
ALERTMANAGER_PAGERDUTY_SERVICE_KEY=your-service-key
```

### Troubleshooting

**Services won't start**:
```bash
# Check if .env file exists and has correct values
ls -la .env

# Verify environment variables are loaded
docker-compose -f docker-compose.monitoring.yml config
```

**Authentication failures**:
- Verify credentials in `.env` match what you're using to login
- Check Grafana logs: `docker logs grafana`
- Redis authentication errors: verify `REDIS_PASSWORD` is set

### Data Persistence

By default, data is stored in Docker volumes. To use host paths for easier backup:

1. Uncomment and set these in `.env`:
   ```bash
   PROMETHEUS_DATA_PATH=./data/prometheus
   GRAFANA_DATA_PATH=./data/grafana
   LOKI_DATA_PATH=./data/loki
   REDIS_DATA_PATH=./data/redis
   ALERTMANAGER_DATA_PATH=./data/alertmanager
   ```

2. Create directories with proper permissions:
   ```bash
   mkdir -p data/{prometheus,grafana,loki,redis,alertmanager}
   chmod -R 755 data/
   ```

### Stopping the Stack

```bash
# Stop all services
docker-compose -f docker-compose.monitoring.yml down

# Stop and remove volumes (DELETES ALL DATA)
docker-compose -f docker-compose.monitoring.yml down -v
```

## Security Best Practices

1. **Never commit `.env` files** - They contain sensitive credentials
2. **Rotate passwords regularly** - Update credentials every 90 days
3. **Use strong passwords** - Minimum 32 characters, generated randomly
4. **Restrict network access** - Use firewalls to limit who can access monitoring services
5. **Enable HTTPS** - Configure reverse proxy with SSL/TLS in production
6. **Monitor access logs** - Review who is accessing monitoring dashboards
7. **Backup encrypted** - Encrypt backups of monitoring data

## Support

For issues or questions:
- Check service logs: `docker-compose logs <service-name>`
- Review container health: `docker-compose ps`
- Inspect configurations: `docker-compose config`
