---
type: object
cluster: topology
universe: live
status: verified 2026-12-24 at 242a47f57, updated 2026-12-29 for the earlier-failure step
entity: backend/src/services/agent/runtime_snapshot.py
---

# Turn reset

The rules that stop one message's temporary state from leaking into the next. They live in three places, not one.

## Why this shape

The checkpoint keeps every saved field between turns. Without a reset, an old `user_confirmed` could skip an approval, and an old error count could end a new turn early.

One list is not enough. Some callers, such as the LangGraph dev server and some evals, never use the shared turn builders. So the graph also resets fields itself.

## Shape

| Where | When it runs | What it covers |
|---|---|---|
| `turn_reset_fields` `runtime_snapshot.py:55` | as the turn input is built, for streams and jobs | 26 fields |
| `preprocessing_node` `_nodes_classify.py:222` | first node of every new turn | 20 keys: 13 shared with the list above, 7 of its own |
| `_clear_stale_pending_confirmation` `agent_execution_service.py:1123` | before a new message, if an unanswered approval is still pending | that approval, plus 5 fields |

Only the third can remove a pending approval. It survives any turn input until the checkpoint itself is written.

**In both main lists:** `plan`, `plan_reasoning`, `reflection_count`, `compaction_count`, `tool_loop_count`, `error_count`, `last_error`, `last_error_info`, `user_confirmed`, `pending_confirmation`, `page_filter`, `retrieval_status`, `prior_failure_notices`.

**Only in preprocessing:** `_reflection_result`, `_force_synthesis_fired`, `turn_index`, `identity_ledger`, `identity_current_references`, `tool_operation_protocol_version`, `tool_operation_turn_id`. The last five are updated here rather than cleared.

**Must carry over:** `turn_index` and `identity_ledger`. Adding either to `turn_reset_fields` would overwrite the saved value on every turn. There is one deliberate exception: a stream turn with a `branch_document_id` starts with an empty ledger.

**In neither list:** `tools_all_deduped`. The tool nodes write it on each batch, so a value from the last turn stays until this turn's first batch.

## Connected to

- **owns:** the choice of what is temporary
- **owned-by:** both turn builders, and the first node of the [Main graph](main-graph.md)
- **joins:** [Agent state](agent-state.md)
- **looks-like-but-is-not:** `runtime_state_fields` `runtime_snapshot.py:95`, which sets this turn's frozen tools and skills

## If you change this

- **Hits:**
  - Streams and jobs together, for an edit to `turn_reset_fields`.
  - The dev server and other direct graph callers, **only** if you also edit `preprocessing_node`.
  - `backend/tests/unit/agent/test_turn_state_carry_r8.py`, which runs two turns on one checkpoint and checks that neither builder sets `turn_index`.
- **Does not hit:** resuming an approval. A resume continues the paused turn, so it does not run `preprocessing_node` again.

For a new temporary field, add it to both main lists unless you can say why one is enough.

## Surfaces

| Surface | Role |
|---|---|
| `api/agent/streaming.py`, `agent_execution_service.py` | apply the shared list |
| `_nodes_classify.py` | applies the in-graph list |
| `backend/tests/eval/nous_dev/paired.py` | applies the shared list |

## See

- Source: [`runtime_snapshot.py`](../../../../backend/src/services/agent/runtime_snapshot.py)
