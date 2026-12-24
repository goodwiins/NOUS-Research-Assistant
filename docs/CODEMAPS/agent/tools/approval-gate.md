---
type: object
cluster: tools
universe: live
status: verified 2026-12-24 at 242a47f57
entity: backend/src/services/agent/_nodes_tools.py
---

# Approval gate

The pause that lets a person accept or refuse a tool call that changes something. The conversation stops, its state is saved, and an answer resumes it.

## Why this shape

The answer can arrive hours later, on another server process. So the pause lives in the saved checkpoint, not in memory. The answer must also match the exact action that was shown, so each request carries an approval ID.

## Shape

```text
model proposes calls -> router sees a "destructive" tag -> interrupt node pauses
  -> run is parked as awaiting_confirmation -> person answers
  -> run is claimed -> approval ID is checked -> graph resumes -> tool node, or cancelled
```

- **There are two pause nodes.** The main path has `interrupt_node` `_nodes_tools.py:315`. Research and writing get `interrupt_node_fn` `subgraphs/_factory.py:391`. Data has none.
- **Arguments are fixed before the pause** by `freeze_destructive_tool_calls` `_nodes_tools.py:489`, so what runs is what was shown.
- **The approval ID** is a hash of the thread, run, user, checkpoint, interrupt and full action: `pending_approval` `confirmation_service.py:41`. `require_approval` `confirmation_service.py:99` rejects any other ID.
- **One answer wins.** `claim_awaiting_run_for_confirmation` `agent_run_service.py:977` moves the run from waiting to running in one database update.
- **Each decision is recorded** by `record_hitl_decision` `_nodes_tools.py:281`. A failed audit write is logged and does not stop the turn.

One card covers the whole batch. If any call in the batch needs approval, the harmless calls wait with it.

## Connected to

- **owned-by:** the [Main graph](../topology/main-graph.md) and each [Specialist subgraph](../topology/specialist-subgraph.md) that has a pause node
- **joins:** [Tool registry](tool-registry.md), for the tag
- **joins:** [Checkpointer](../runs/checkpointer.md), which holds the pause
- **joins:** [Durable run](../runs/durable-run.md), which holds the waiting status and approval ID
- **looks-like-but-is-not:** approvals for a paired computer's Codex run, in `backend/src/services/harness/approvals.py`
- **looks-like-but-is-not:** `tool_actions.py`, which guards changes requested through a harness

## If you change this

- **Hits:**
  - Both pause nodes. A rule added to one does not reach the other.
  - Two resume paths: `confirm_agent_action` `api/agent/execute.py:868` for jobs and `stream_confirm_agent` `api/agent/execute.py:1187` for streams.
  - Every client that shows the card: `frontend/`, `terminal/` and the CLI must send the approval ID back unchanged.
  - Conversations that are paused now, if you rename a node or change what the hash covers.
- **Does not hit:** the double-run guard. An approved call still goes through [Tool operation](tool-operation.md).

### Traps

- **Code before `interrupt()` runs twice,** once at the pause and again on resume. Put side effects after it.
- **The two nodes differ on refusal.** The subgraph version answers every waiting call with a `cancelled_by_user` tool message. The main version adds only a text message.

## Surfaces

| Surface | Role |
|---|---|
| `_builders.py`, `subgraphs/_factory.py` | decide when to pause |
| `confirmation_service.py` | makes and checks the approval ID |
| `api/agent/execute.py`, `api/agent/streaming.py` | receive the answer |
| `models/agent_hitl_audit.py` | stores the decision |

## See

- Contract: [agent approvals](../../../engineering/agent-approvals.md)
- Tests: `backend/tests/unit/agent/test_confirmation_service.py`, `backend/tests/integration/test_agent_approval_conformance.py`
