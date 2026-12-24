---
type: object
cluster: runs
universe: live
status: verified 2026-12-24 at 242a47f57
entity: backend/src/shared/enums.py
---

# Stream event

One named message sent to the browser or terminal while a turn runs. The names are in `AgentStreamEvent` `shared/enums.py:297`.

## Why this shape

The names were once typed by hand in several places, and the copies drifted. Now one list defines them, and a test on each side fails if server and web client disagree.

## Shape

There are 18 names. Each message carries a sequence number, so a client that drops off can ask for everything after the last one it saw.

- **Three names end a stream:** `done`, `error` and `confirmation`. See `TERMINAL_STREAM_EVENTS` `shared/enums.py:390`. After `confirmation` the turn is not over: the answer opens a new stream.
- **Sending:** `_SeqEmitter` `api/agent/streaming.py:1587` numbers each message and copies it to Redis.
- **Reconnecting:** `resume_stream` `api/agent/execute.py:1572`.

### Two histories, two lists of names

| | Stream buffer | Event ledger |
|---|---|---|
| Where | Redis, `stream_buffer.py` | PostgreSQL, `run_event_store.py` |
| Names | `AgentStreamEvent`, for example `tool_start` | `RunEventType` `run_event_types.py:40`, for example `tool.started` |
| Kept | one hour, last 5,000 messages | as long as the run row |
| Used to reconnect | normal turns | Codex runs |

A normal turn's text is **not** replayed from the ledger. If the buffer has expired and an approval is still waiting, `resume_stream` rebuilds the approval card from the checkpoint.

## Connected to

- **owned-by:** the stream of one [Durable run](durable-run.md)
- **joins:** [Approval gate](../tools/approval-gate.md), through `confirmation`
- **looks-like-but-is-not:** `RunEventType`, the ledger's names
- **looks-like-but-is-not:** `approval_required`, which only Codex runs send. Normal turns send `confirmation`.

## If you change this

- **Hits:**
  - `frontend/src/services/agentStreamEvents.ts`, the web copy of the names, and the code that handles each one.
  - `terminal/src/adapter.ts`, which has its own `switch` on the names. The contract tests below do not read it.
  - `backend/tests/contract/test_sse_event_vocabulary.py` and `frontend/src/services/__tests__/agentStreamEvents.contract.test.ts`.
- **Does not hit:** clients that poll for a job's status.

Treat existing names as fixed. Clients that are already open depend on them.

## Surfaces

| Surface | Role |
|---|---|
| `api/agent/streaming.py` | sends events for normal turns |
| `api/agent/harness_streaming.py` | turns ledger events into stream events for Codex runs |
| `stream_buffer.py` | keeps recent messages for reconnecting |

## See

- Source: [`enums.py`](../../../../backend/src/shared/enums.py), [`stream_buffer.py`](../../../../backend/src/services/agent/stream_buffer.py)
- Tests: `backend/tests/agent/test_streaming_resume.py`
