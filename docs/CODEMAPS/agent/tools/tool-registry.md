---
type: object
cluster: tools
universe: live
status: verified 2026-12-24 at 242a47f57
entity: backend/src/services/agent/tool_registry.py
---

# Tool registry

The one list of the agent's tools and their rules. The class is `ToolRegistry` `tool_registry.py:72`; the list itself is `TOOL_REGISTRY` `tools.py:555`.

## Why this shape

Model binding, graph routing, approval and execution all need the same facts about a tool. One code-owned list stops them from disagreeing. The database may store a tool's metadata, never its code.

## Shape

Each entry is a `ToolDescriptor` `tool_registry.py:57`:

| Field | Decides |
|---|---|
| `intents` | which intents get the tool on the main path. `general` also gets every tool that has a subgraph, through `descriptors_for_main`. The classifier's prompt lists only `general`'s own tools |
| `subgraphs`, `subgraph_positions` | which subgraphs get it, and in what order |
| `policy_tags` | approval, longer timeout, no outer retry, need for user context |
| `effect_mode` | how a write is recorded: `read_only`, `local_transaction` or `external` |
| `enabled`, `availability_condition` | whether it can be used at all |
| `exposed_in_all_tools` | whether it appears in `ALL_TOOLS` |

At this commit there are 25 tools. 22 are in `ALL_TOOLS`. Eight change something, and all eight need approval:

| Effect | Tools |
|---|---|
| `local_transaction` | `create_project`, `add_document_to_project`, `create_project_note` |
| `external` | `ingest_arxiv_papers`, `create_draft`, `revise_draft`, `execute_code`, `forget_memory` |

The registry checks itself when it is built. A tool that writes must carry both the `destructive` and `no_outer_retry` tags, or the import fails.

**The function bodies in `tools.py` never run.** They supply the name, docstring and arguments that the model sees. The work is in `execute_tool` and the `_tool_*` functions behind it.

## Connected to

- **owns:** the tool names, tags and order
- **joins:** [Tool projection](tool-projection.md), which picks this turn's tools from it
- **joins:** [Approval gate](approval-gate.md), which reads the `destructive` tag
- **joins:** [Tool operation](tool-operation.md), which reads `effect_mode`
- **looks-like-but-is-not:** `AGENT_TOOLS` `tools_impl.py:153`, a separate list of hand-written schemas

## If you change this

- **Hits:**
  - What the model sees and may call, on the main path and in each subgraph that lists the tool.
  - `backend/tests/unit/services/test_agent_tool_registry.py`, which pins the names per intent and per subgraph.
  - The registry hash, when any field in the table above changes. **If runtime snapshots are on,** a conversation paused for approval before the deploy can no longer run its tool: see [Tool projection](tool-projection.md).
- **Does not hit:** the hash, if you edit only a docstring or an argument schema. The hash covers the metadata, not the text that the model reads.

### Traps

- **A tag is not enough in the data subgraph.** It has no approval step: see [Specialist subgraph](../topology/specialist-subgraph.md).
- **The check has a gap.** It catches a write without the `destructive` tag. It cannot catch a write whose `effect_mode` was left at the default, `read_only`.

## Surfaces

| Surface | Role |
|---|---|
| `tools.py` | declares the tools and builds the list |
| `_builders.py`, `subgraphs/_factory.py` | route on the tags |
| `_nodes_tools.py`, `tools_impl.py` | enforce the tags and effects |
| `runtime_snapshot.py` | stores the hash and metadata |

## See

- Source: [`tool_registry.py`](../../../../backend/src/services/agent/tool_registry.py)
- Tests: `backend/tests/unit/agent/test_tool_registry_policy.py`
