---
type: object
cluster: tools
universe: live
status: verified 2026-12-24 at 242a47f57
entity: backend/src/services/agent/tool_operations.py
---

# Tool operation

A database row that says "this exact change has been claimed". It stops a replayed turn from making the same project, note or draft twice.

## Why this shape

A tool can finish its work just before the process dies, with no checkpoint saved. The turn is then replayed and calls the tool again. Only a record outside the graph can show that the work was already done.

## Shape

The row is `AgentToolOperation` `models/agent_tool_receipt.py:43`. Its identity is the organization, user, thread, user turn and the model's call ID: `ToolOperationKey` `tool_operations.py:64`. The tool name and a hash of the arguments are compared too. A mismatch is a conflict, not a new claim.

| State | Meaning |
|---|---|
| `claimed` | someone won the right to run it |
| `dispatched` | an outside task was started and its ID is saved |
| `completed` | the result is saved, and a replay returns it |
| `unknown` | it may or may not have run, so it is never replayed |

How a tool uses the row depends on its `effect_mode`:

- **`local_transaction`:** the claim, the change and the result commit together in `_execute_local_operation` `tools_impl.py:1956`. An error rolls back all three.
- **`external`:** the claim commits first, then the tool runs: `_execute_external_operation` `tools_impl.py:2006`. If the claim cannot be saved, the tool does not run.

For external tools, `claim_operation` `tool_operations.py:199` also blocks the same arguments under a new call ID in the same turn when an earlier attempt is unfinished, uncertain or failed. After a success, the same arguments may run again under a new call ID.

## Connected to

- **owns:** the outcome of each write
- **owned-by:** `execute_tool`, which decides when to claim
- **joins:** [Tool registry](tool-registry.md), for `effect_mode`
- **joins:** [Turn reset](../topology/turn-reset.md), which sets `tool_operation_turn_id`, the turn part of the identity
- **looks-like-but-is-not:** `AgentToolReceipt` `models/agent_tool_receipt.py:21`, the older table in the same file. No code in `backend/src/` reads or writes it at this commit.
- **looks-like-but-is-not:** `tool_dedupe.py`, which only skips repeated calls inside one turn

## If you change this

- **Hits:**
  - Every tool that writes: eight at this commit.
  - Replays that are in progress, if you change the identity. Old rows would no longer match, and a change could run twice.
  - Recovery of `create_draft`, the only tool that uses `dispatched`.
- **Does not hit:** read-only tools. They never claim.

These functions never commit. The caller does.

## Surfaces

| Surface | Role |
|---|---|
| `_nodes_tools.py` | builds the key and refuses writes without a turn ID |
| `tools_impl.py` | claims, runs and records |
| `_nodes_classify.py` | sets the turn ID |

## See

- Source: [`tool_operations.py`](../../../../backend/src/services/agent/tool_operations.py)
- Tests: `backend/tests/integration/test_agent_tool_operation_concurrency.py` (needs PostgreSQL), `backend/tests/unit/agent/test_tool_operation_results.py`
