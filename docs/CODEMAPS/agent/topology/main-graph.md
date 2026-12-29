---
type: object
cluster: topology
universe: live
status: verified 2026-12-24 at 242a47f57, updated 2026-12-29 for the earlier-failure step
entity: backend/src/services/agent/_builders.py
---

# Main graph

The outer LangGraph `StateGraph` that every chat turn runs through, unless the stream fast path answers it first. Built by `build_agent_graph` `_builders.py:181`.

## Why this shape

Work that needs a specialist prompt and tool set goes to a compiled subgraph. Everything else stays on the main path, which is what the code calls "general".

Every route ends at `memory_save_node`, so there is one place that saves memory and one exit. Loops are bounded three ways: tool rounds, errors, and total graph steps.

## Shape

```text
preprocessing_node
  research | writing | knowledge_graph -> specialist subgraph -> memory_save_node -> END
  anything else -> planner_node -> llm_node
      llm_node             -> tool_node | prior_failure_node | force_synthesis_node | reflection_gate
      tool_node            -> compactor_node | force_synthesis_node | memory_save_node
      compactor_node       -> llm_node
      prior_failure_node   -> interrupt_node | compactor_node
      interrupt_node       -> tool_node | reflection_gate
      force_synthesis_node -> reflection_gate
      reflection_gate      -> memory_save_node | llm_node
```

- **Intent routing:** `route_by_intent` `_nodes_classify.py:390`. A turn with an exact PDF answer skips the specialists.
- **After the model:** `should_continue` `_builders.py:93`. It checks in this order: unavailable tools, error limit, approval, loop limit.
- **After the planner:** `route_after_planner_node` `_builders.py:160`. A capability limit goes straight to `memory_save_node`.
- **After tools:** `route_after_tool_node` `_builders.py:137`. A finished draft or a capability limit ends the turn. A batch made only of repeats goes to forced synthesis.
- **Before approval:** `should_continue` still returns `interrupt_node`; the edge map sends that to `prior_failure_node`. `make_route_after_prior_failure` `prior_failure.py:186` goes to `compactor_node` when an earlier failure answered the batch, otherwise to `interrupt_node`. See [Approval gate](../tools/approval-gate.md).
- **After approval:** `after_interrupt` `_builders.py:167`.
- **Limits:** `MAX_TOOL_LOOPS` `_builders.py:74` is 6, `MAX_ERRORS` `_builders.py:75` is 3, and `RECURSION_LIMIT` `_builders.py:85` is 50 steps.
- **Revisions:** at most 2 in a turn, in `make_reflection_gate` `reflection.py:1213`. The model critique runs only for research and writing by default. The fixed fabrication checks run for every intent, but skip a server-written draft status. A revision after a draft has started binds no tools.
- **Compile cache:** `_COMPILED_GRAPH_CACHE` `_builders.py:336` keeps one compiled graph per checkpointer and store pair.

## Connected to

- **owns:** the main-path nodes and routers
- **owned-by:** the turn runners that call `compile_agent_graph` `_builders.py:344`
- **joins:** [Specialist subgraph](specialist-subgraph.md), [Agent state](agent-state.md), [Turn reset](turn-reset.md)
- **looks-like-but-is-not:** `graph.py`, which only re-exports the builders

## If you change this

- **Hits:**
  - `backend/tests/unit/services/test_agent_graph_topology.py`, which pins the exact nodes and edges, subgraphs included. Re-record it only for an intended change, and say so in the PR.
  - Conversations paused for approval, if you rename or remove the node they are paused at.
  - `RECURSION_LIMIT`, if you raise a loop limit. Its size is derived from the loop limits in the comment above it.
  - Tests that patch `compile_agent_graph` on `src.services.agent.graph`, if you move or rename it.
- **Does not hit:** the routers, interrupt and forced synthesis inside research, writing and data. The factory has its own copies, so a rule changed here must be changed there too.

## Surfaces

| Surface | Role |
|---|---|
| `api/agent/streaming.py` | compiles and streams a turn; resumes an approval |
| `agent_execution_service.py` | compiles and runs a job turn; resumes an approval |
| `api/agent/execute.py`, `visualization.py` | read checkpoint state or draw the graph |
| `backend/langgraph.json` | dev server entry, `create_graph` `_builders.py:403` through `graph.py` |

`classify_fast_path_turn` `fast_path.py:87` can answer a streamed turn without this graph.

## See

- Source: [`_builders.py`](../../../../backend/src/services/agent/_builders.py)
