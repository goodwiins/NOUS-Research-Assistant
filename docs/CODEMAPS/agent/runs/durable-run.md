---
type: object
cluster: runs
universe: live
status: verified 2026-12-24 at 242a47f57
entity: backend/src/services/agent/agent_run_service.py
---

# Durable run

One row per agent turn: who asked, in which thread, and how it ended. The row is `AgentRun` `models/agent_run.py:69`.

## Why this shape

Live job status is in Redis, which can lose it. The row survives a restart. It also enforces two rules that Redis cannot: one active run per thread, and one run per client request.

## Shape

```text
queued -> running <-> awaiting_confirmation -> completed | failed | cancelled
                 -> stopping -> cancelled
```

The full list is `JobStatus` `shared/enums.py:15`. It also has `recovering`, used by Codex runs, and `delegated`, meant for a run that waits on a child Codex run. No code sets `delegated` at this commit. The three end states are final.

- **Accepting a turn:** `accept_submission` `agent_submission_service.py:870` commits the user message, the run, its first ledger event and an `agent_outbox` row together. Only then may the client be told "accepted".
- **Starting it:** streams use `mark_submission_dispatched` `agent_submission_service.py:1184`. Queued jobs use `claim_execution` `agent_run_service.py:1082`, which succeeds at most once per run.
- **Ending it:** `finalize_submission` `agent_submission_service.py:1304`. A run left active blocks the next message in its thread.
- **Cleaning up:** `_sweep_stale_agent_runs` `tasks/agent_run_tasks.py:404` closes abandoned runs, normally as failed. It never runs a turn again, because its tools may already have changed something.

## Connected to

- **owns:** the run's status, its waiting approval ID and its event ledger
- **owned-by:** a thread
- **joins:** [Approval gate](../tools/approval-gate.md), for the waiting state
- **joins:** [Stream event](stream-event.md), whose replay is checked against the run
- **looks-like-but-is-not:** the Redis job record in `job_store.py`, which pollers read first
- **looks-like-but-is-not:** the [Checkpointer](checkpointer.md), which holds the conversation, not the run

## If you change this

- **Hits:**
  - `JobStatus`: the check constraint on the table, so a new value needs a migration. A new active status must also join the one-active-run index, `AGENT_RUN_ACTIVE_THREAD_PREDICATE` `models/agent_run.py:57`.
  - Streams, queued jobs and Codex runs, which all use this table.
  - Clients that poll for status.
- **Does not hit:** the graph. Its nodes do not depend on the run row.

### Traps

- **Do not query the table directly.** Go through the two service files. User-facing reads must filter by organization and user.
- **The outbox is not a queue for normal turns.** Nothing polls it to start them. Only Codex runs are picked up from it, in `backend/src/services/harness/delivery.py`.

## Surfaces

| Surface | Role |
|---|---|
| `agent_submission_service.py` | accepts, starts, stops and ends |
| `agent_run_service.py` | claims, leases and reads |
| `run_event_store.py` | the ordered ledger of what happened |
| `api/agent/execute.py`, `api/agent/streaming.py` | the endpoints |
| `tasks/agent_run_tasks.py` | queued execution and the sweeper |

## See

- Source: [`agent_run_service.py`](../../../../backend/src/services/agent/agent_run_service.py), [`agent_submission_service.py`](../../../../backend/src/services/agent/agent_submission_service.py)
- Tests: `backend/tests/unit/agent/test_agent_run_service.py`, `backend/tests/unit/api/test_agent_stream_atomic_accept.py`
