---
type: object
cluster: topology
universe: live
status: verified 2026-12-24 at 242a47f57
entity: backend/src/services/agent/state.py
---

# Agent state

`AgentState` `state.py:15` is the one typed dictionary passed through every node and saved in the conversation's checkpoint. It has 53 fields.

## Why this shape

The main graph and the three subgraphs share this one type, so a value written in a subgraph is visible afterwards without translation.

The cost is that almost every field **outlives the turn**. A field keeps its last value in the checkpoint until something overwrites it. That is why [Turn reset](turn-reset.md) exists.

## Shape

- **How values merge:** a new value replaces the old one, with two exceptions.
  - `messages` `state.py:24` merges by message id. The same id replaces a message, and a new id adds one.
  - `pruned_papers` `state.py:120` is untracked, so it is never saved in the checkpoint.
- **Where a turn starts:** two builders make the starting state and must stay in step: `initial_state` `api/agent/streaming.py:2760` for streams, and `initial_state` `agent_execution_service.py:3129` for jobs.
- **Optional fields:** `NotRequired` fields may be missing in old checkpoints. Read them with `.get()`.

| Group | Main fields | Written by |
|---|---|---|
| Conversation | `messages` | most nodes |
| Request | `page_context`, `attachment_ids`, `model`, `use_rag`, `document_only` | the two builders |
| Preparation | `intent`, `retrieved_contexts`, `user_memories`, `turn_index` | `preprocessing_node` and its subtasks |
| Frozen tools | `runtime_snapshot_id`, `runtime_tool_names`, `tool_registry_hash` | `runtime_state_fields` `runtime_snapshot.py:94` |
| Loop control | `tool_loop_count`, `error_count`, `tools_all_deduped`, `_force_synthesis_fired` | tool, model and synthesis nodes |
| Approval | `user_confirmed`, `pending_confirmation` | interrupt nodes |
| Quality | `plan`, `reflection_count`, `_reflection_result` | planner and reflection |
| Identity evidence | `identity_ledger`, `identity_current_references` | preprocessing and tool nodes |

`identity_ledger` records which ids the agent has seen. It is **evidence, not permission**: tools still check ownership.

## Connected to

- **owns:** the field list and the merge rules
- **owned-by:** the [Main graph](main-graph.md) and each [Specialist subgraph](specialist-subgraph.md)
- **joins:** [Turn reset](turn-reset.md)
- **looks-like-but-is-not:** the graph's `configurable` values, which carry plain ids such as `user_id` and `organization_id`. Never put a database session or user object in either place.

## If you change this

- **Hits:**
  - Both builders, if the field comes from the request.
  - The reset lists, if the value must not reach the next turn. Decide this for every new field.
  - Existing checkpoints, which will not have a new field and may still hold a removed one.
  - `backend/scripts/check_coverage_ratchet.py`, which sets a coverage floor for `state.py`.
- **Does not hit:** the HTTP or stream format, unless code also copies the field into a response or event.

## Surfaces

| Surface | Role |
|---|---|
| Graph nodes | read and write |
| `api/agent/streaming.py`, `agent_execution_service.py` | write the start of a turn; read the result |
| `backend/tests/eval/nous_dev/paired.py` | builds state from the shared reset list |

## See

- Source: [`state.py`](../../../../backend/src/services/agent/state.py)
