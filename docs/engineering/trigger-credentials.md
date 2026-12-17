# Trigger backend credentials

No user access token and no Supabase service-role key goes into a Trigger.dev
payload, run metadata, tag or log. Trigger tasks reach the backend with one of
three credentials, each bound to its purpose:

| Credential | Minted by | Lifetime | Accepted on |
| --- | --- | --- | --- |
| `trigger:agent` ticket | Next.js `/api/trigger/agent/execute` | 90 minutes | `POST /api/v1/agent/execute`, `GET /api/v1/agent/jobs/{id}`, `POST /api/v1/agent/confirm/{id}` |
| `trigger:service` JWT | `src/trigger/_lib/backend-client.ts`, per request | 2 minutes | the one method and path it names, within the allowlist below |
| Batch capability | backend `trigger-batch-admission` (GOO-986) | backend-owned | the `trigger-batch` process and poll routes only |

## Agent ticket

The execute route verifies the Supabase user, asks the backend to admit the run
(with the user's token, server to backend; GOO-1025), then signs a ticket with
`sub` = the user ID and `run` = the newest user turn's `client_message_id`.
The Trigger payload carries that ticket and the user ID, never the access
token. The ticket starts only its own run: `/agent/execute` returns 403 when
the request's newest user turn carries another `client_message_id`, and both
dispatch modes dedupe on that key, so a replayed ticket resolves to the same
job. The job poll and confirm routes return 403 to a ticket unless the job's
`agent_runs` row was dispatched under that same `client_message_id`; a missing
row or a failed read is refused too. A normal user session is not bound to a
run. When a call returns 401 after the task has waited, the task ends as
`failed` with the error `agent ticket expired`. The backend tenant middleware and the HTTP auth dependency apply the same
route allowlist. If the Trigger API rejects the run, the route logs only the
status, because the error body could echo the ticket.

Configure `TRIGGER_AGENT_SIGNING_KEY` with the same independent random secret
(at least 32 bytes) on the **frontend server** (Vercel) and **backend**. Do not
expose it through a `NEXT_PUBLIC_` variable. A missing or short key makes the
route answer 503 and the backend reject every ticket.

## Service identity

Other Trigger jobs sign a `trigger:service` JWT per request. Configure a
different `TRIGGER_SERVICE_SIGNING_KEY` on **Trigger.dev** and **backend**, plus
the same `TRIGGER_SERVICE_USER_ID` on both. The ID must name an existing active
backend user; its organization and permissions bound service requests, and the
backend will not provision it from a service JWT. The worker status and health
routes also require that user in `PLATFORM_OPERATOR_USER_IDS`. The JWT binds
one HTTP method and path (the path without its query string or fragment, as
the backend sees it), and the backend limits it to the allowlist in
[`backend/src/core/security.py`](../../backend/src/core/security.py):
`POST /api/v1/arxiv/search`, `POST /api/v1/arxiv/ingest`,
`GET /api/v1/workers/status` and `GET /api/v1/workers/health`. Batch document
processing sends only its capability header, and `/health` is public, so
neither carries a service JWT. A task whose service key or user ID is missing
fails its backend call before any request is sent. The unused
`cache-warm-after-processing` task makes no backend call (GOO-479).

## Key rules

The backend rejects every Trigger credential when the agent and service keys
are equal, or when either equals `JWT_SECRET_KEY` or `SUPABASE_JWT_SECRET`:
the frontend holds the agent key and Trigger.dev holds the service key, so a
shared key would let one holder mint another credential.

The backend also refuses to start when a Trigger key equals `JWT_SECRET_KEY`
or `SUPABASE_JWT_SECRET`, when the two Trigger keys are equal, or when a set
Trigger key is shorter than 32 bytes (UTF-8). A holder of a key shared with a
session signer could sign an ordinary user session, which no Trigger check
would see. Unset keys still load.

`BACKEND_API_URL` in Trigger.dev defaults to `https://localhost:8000`. Set it
to the deployed HTTPS backend URL. Local HTTP development needs an explicit
`BACKEND_API_URL=http://localhost:8000` override.

The route-scoping regression tests are
[`backend/tests/unit/core/test_trigger_backend_auth.py`](../../backend/tests/unit/core/test_trigger_backend_auth.py);
the payload and client tests are in
[`frontend/src/lib/__tests__/`](../../frontend/src/lib/__tests__/) and
[`tests/trigger/`](../../tests/trigger/).
