---
type: object
cluster: runs
universe: live
status: verified 2026-12-24 at 242a47f57
entity: backend/src/services/agent/checkpointer.py
---

# Checkpointer

The store that saves the graph's state for each thread, so a conversation can pause, continue or move to another process. One shared instance comes from `get_checkpointer` `checkpointer.py:51`.

## Why this shape

An approval can wait for hours, so its state must survive a restart. If PostgreSQL is not available, the app raises an error instead of quietly keeping state in memory, where the pause would be lost.

## Shape

- **Storage:** LangGraph's `AsyncPostgresSaver`, in three tables keyed by thread: `checkpoints`, `checkpoint_writes` and `checkpoint_blobs`.
- **Address:** `get_db_uri` `checkpointer.py:33` turns the app's database URL into the plain `postgresql://` form that psycopg needs.
- **Connections:** one pool of at most 8, `_SHARED_MAX_SIZE` `_pool_utils.py:36`, shared with long-term memory. Keepalives hold idle connections open during a pause.
- **Memory fallback:** allowed only in a throwaway environment, or when `ALLOW_MEMORY_FALLBACK` is set. The rule is in `require_durable_or_fallback` `_pool_utils.py:120`.
- **Tables:** LangGraph creates them, not Alembic. If the app's login may not create tables, `setup_or_verify` `langgraph_schema.py:88` checks that they are current and stops if they are behind.
- **Custom types:** `ReflectionResult` is the only project type on the list that may be read back.

## Connected to

- **owns:** saved [Agent state](../topology/agent-state.md), including a waiting approval
- **joins:** [Main graph](../topology/main-graph.md), which is compiled with it and cached against it
- **joins:** [Approval gate](../tools/approval-gate.md), whose approval ID includes the checkpoint ID
- **looks-like-but-is-not:** the chat transcript, which is in `chat_messages`
- **looks-like-but-is-not:** long-term memory in `memory.py`, which uses the same pool but outlives a thread

## If you change this

- **Hits:**
  - Every saved conversation, if you change how state is written or read.
  - Long-term memory, if you change the pool.
  - A LangGraph upgrade that adds a table migration. A login that cannot create tables needs the owner setup step first: see the [database role runbook](../../../runbooks/app-database-role.md).
  - `tasks/retention_tasks.py`, which deletes rows from the three tables by name.
- **Does not hit:** the chat history that users see, or a run's status.

### Traps

- **A new custom type in state must be added to the allowed list** in `get_checkpointer`. Prefer plain dictionaries and lists.
- **Nothing here closes the pool.** `close_shared_langgraph_pool` `_pool_utils.py:106` does that once, at shutdown.

## Surfaces

| Surface | Role |
|---|---|
| `backend/src/main.py` | opens it at startup |
| `agent_execution_service.py`, `api/agent/streaming.py` | read and resume state |
| `visualization.py` | reads state for the trace view |
| `tasks/retention_tasks.py` | deletes old rows |

## See

- Source: [`checkpointer.py`](../../../../backend/src/services/agent/checkpointer.py), [`_pool_utils.py`](../../../../backend/src/services/agent/_pool_utils.py)
- Tests: `backend/tests/unit/agent/test_langgraph_schema.py`
