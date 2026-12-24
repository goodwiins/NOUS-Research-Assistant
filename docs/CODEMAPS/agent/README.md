# Agent graph map

A map of the LangGraph agent for people and agents who are about to edit it. Each card says what a thing is, why it has that shape, and what else moves when you change it.

The code is the source of truth. The rules are in [gotchas](../../engineering/gotchas.md) and [backend standards](../../engineering/backend.md). The full file list is in the [agent package README](../../../backend/src/services/agent/README.md).

## Changing something? Open these cards

| If you are changing | Open |
|---|---|
| A node, edge, router or loop limit on the main path | [Main graph](topology/main-graph.md) |
| Research, writing or data behavior, or the subgraph factory | [Specialist subgraph](topology/specialist-subgraph.md) |
| A field in `AgentState`, or who writes it | [Agent state](topology/agent-state.md), then [Turn reset](topology/turn-reset.md) |
| What carries over, or must not carry over, to the next message | [Turn reset](topology/turn-reset.md) |
| A tool's name, tags, effect or branches; a new tool | [Tool registry](tools/tool-registry.md), then [Tool projection](tools/tool-projection.md) |
| Which tools the model gets on a turn | [Tool projection](tools/tool-projection.md) |
| What needs approval, or how an answer resumes the turn | [Approval gate](tools/approval-gate.md) |
| How a write avoids running twice | [Tool operation](tools/tool-operation.md) |
| Run status, starting, stopping or cleaning up a turn | [Durable run](runs/durable-run.md) |
| What the browser or terminal receives during a turn | [Stream event](runs/stream-event.md) |
| How conversation state is saved | [Checkpointer](runs/checkpointer.md) |

Retrieval, memory, reflection and the model setup have no cards. Their entry points are in the [inventory](../agent-graph-inventory.md).

## Names that mislead

- **`graph.py` does not build the graph.** `_builders.py` does. `graph.py` re-exports names, and it also owns `_build_llm`.
- **"Data" and "knowledge graph" are the same branch.** The intent is `knowledge_graph`; the subgraph, file and node prefix are `data`.
- **"General" is not a subgraph.** It is the main graph's own planner, model and tool loop.
- **`rag_node`, `memory_retrieval_node` and `intent_classifier_node` are not nodes in the graph.** Retrieval, memory recall and classification run in parallel inside `preprocessing_node`.
- **`subgraphs/AGENTS_*.md` are model prompts,** not contributor guides.
- **`tools.py` does not do the work.** Its functions only describe tools to the model. `tools_impl.py` runs them.
- **Stream events and run events are different lists.** `tool_start` goes to the browser; `tool.started` goes in the database ledger.
- **`agent_tool_receipts` is not the double-run guard.** `agent_tool_operations` is.

## How to read a card

- **Status:** `verified` names the date and commit at which the claims were checked against source. Check again if the code has moved.
- **Citations:** a symbol, then its file and line. Trust the symbol first: lines drift.
- **Path rule:** a bare file name is in `backend/src/services/agent/`. `api/` and `subgraphs/` paths are in `backend/src/` and the agent package. Other paths are from the repository root.
- **Hits / Does not hit:** first-order effects only.

If a card and the code disagree, the code wins: fix the card in the same change.
