---
type: object
cluster: tools
universe: live
status: verified 2026-12-24 at 242a47f57
entity: backend/src/services/agent/tool_registry.py
---

# Tool projection

The set of tools that one branch may use on one turn. It is worked out by `runtime_tool_descriptors` `tool_registry.py:343`.

## Why this shape

The model is offered tools at one moment and calls them at another. If those two steps used different lists, a tool could run that was never offered. Both use this function.

It can only take tools away. Nothing saved in state or in the database can add one.

## Shape

The function applies these in order:

1. **PDF-only turn:** no tools.
2. **Branch:** `main` uses the turn's intent. `general` also gets every subgraph tool, because weak or failed classification lands there: `descriptors_for_main` `tool_registry.py`. `research`, `writing` and `data` use the subgraph list. An unknown branch gets none.
3. **Bare greeting** on the general path, with nothing retrieved: no tools.
4. **Skill loader:** `load_project_skill` joins only if the saved snapshot allows it.
5. **Snapshot check:** if the turn has a `runtime_snapshot_id`, the saved registry hash and version must match the running code. If not, no tools.
6. **Frozen names:** only tools named in the snapshot stay.

**Snapshots are off by default.** `create_runtime_snapshot` `runtime_snapshot.py:244` saves a row only when `AGENT_TOOL_REGISTRY_ENFORCEMENT_ENABLED` `core/config.py:867` is on, or both project-skill flags are on. Without a row, steps 5 and 6 do not apply and the live registry decides.

If a batch has even one call outside the projection, `unavailable_tool_calls` `_nodes_tools.py:63` reports it and the whole batch is refused. That happens before approval and before any write.

## Connected to

- **owned-by:** [Tool registry](tool-registry.md)
- **joins:** [Agent state](../topology/agent-state.md), which carries the intent and the frozen names
- **joins:** [Approval gate](approval-gate.md), which it runs ahead of
- **looks-like-but-is-not:** `_get_tools_for_intent` `_nodes_llm.py:176`, which ignores the snapshot

## If you change this

- **Hits:**
  - What is bound to the model: `tools_for_runtime_projection` `_nodes_llm.py:119`.
  - What the routers and tool nodes accept, on every branch.
  - The planner and the prompt context, through `runtime_context.py`.
- **Does not hit:** ownership or tenant checks. Those are in the tool code and run on every call.

### Trap: deploying while someone is deciding

With snapshots on, any change to registry metadata changes the hash. A conversation paused on the old hash then gets an empty projection. The user can approve, but the tool is refused as unavailable. They must ask again.

## Surfaces

| Surface | Role |
|---|---|
| `_nodes_llm.py`, `subgraphs/*_agent.py` | bind the tools |
| `_builders.py`, `subgraphs/_factory.py` | route refused batches |
| `_nodes_tools.py` | refuses the batch |
| `runtime_context.py` | describes the tools to the model |

## See

- Source: [`tool_registry.py`](../../../../backend/src/services/agent/tool_registry.py), [`runtime_snapshot.py`](../../../../backend/src/services/agent/runtime_snapshot.py)
- Tests: `backend/tests/unit/services/test_agent_runtime_snapshot.py`
