---
type: object
cluster: topology
universe: live
status: verified 2026-12-24 at 242a47f57, updated 2026-12-29 for the earlier-failure step
entity: backend/src/services/agent/subgraphs/_factory.py
---

# Specialist subgraph

One state machine, built three times: research, writing and data. All three come from `make_specialist_subgraph` `subgraphs/_factory.py:137`. The data subgraph serves the `knowledge_graph` intent.

## Why this shape

The three subgraphs once had separate copies of the same wiring. The factory keeps one copy. Each module supplies only what differs: its model node, prompt, loop limit and a few settings.

## Shape

```text
planner -> llm -> tool -> compactor -> llm
           llm -> prior_failure -> interrupt | compactor     (research and writing only)
           interrupt -> tool | reflection                    (research and writing only)
           llm -> force_synthesis -> reflection
           llm -> reflection -> END | llm
```

Node names carry the prefix, for example `research_llm_node`.

| | Research | Writing | Data |
|---|---|---|---|
| Tools bound in the registry | 10 | 17 | 9 |
| Tool rounds | 5, `MAX_RESEARCH_TOOL_LOOPS` `subgraphs/research_agent.py:45` | 8, `MAX_WRITING_TOOL_LOOPS` `subgraphs/writing_agent.py:42` | 8, `MAX_DATA_TOOL_LOOPS` `subgraphs/data_agent.py:39` |
| Approval step, with the prior-failure step before it | yes | yes | **no**, `has_interrupt` `subgraphs/data_agent.py:207` |
| Model critique in reflection | yes | yes | no; fixed fabrication checks still run |
| Factory nodes recorded by `track_node_execution` | yes | yes | no, `tracked` `subgraphs/data_agent.py:208` |

- **Tool membership** comes from `TOOL_REGISTRY` `tools.py:555`, not from these modules. A turn may get fewer tools than the registry binds: see `runtime_tool_descriptors` `tool_registry.py:362`.
- **Role prompts** are `subgraphs/AGENTS_research.md`, `AGENTS_writing.md` and `AGENTS_data.md`, read by `load_agents_md` `subgraphs/agents_md_loader.py:42`.
- **Before approval:** the router still returns the interrupt node's name, and the edge map sends it to `<name>_prior_failure_node` first. The step comes from `make_prior_failure_node` `prior_failure.py:180`, which the main path uses too.
- **Early exits:** a capability limit or a finished draft leaves the subgraph without reflection.

## Connected to

- **owns:** its planner, model, tool, compactor, prior-failure, interrupt, synthesis and reflection nodes
- **owned-by:** the [Main graph](main-graph.md), which compiles each one as a single node
- **joins:** [Agent state](agent-state.md), which it shares with the main graph
- **looks-like-but-is-not:** the general path, which is part of the main graph

## If you change this

- **Hits:**
  - **All three subgraphs,** for any edit in `_factory.py`.
  - `test_agent_graph_topology.py`, `test_subgraph_factory.py`, `test_agent_tool_registry.py` (tool lists) and `test_subgraph_node_instrumentation.py` in `backend/tests/unit/services/`.
  - Conversations paused for approval, if you rename an interrupt node.
  - `backend/scripts/check_agent_role_assets.py`, if you move or rename a role prompt.
- **Does not hit:** the main path's own router, interrupt and synthesis logic in `_builders.py`, `_nodes_tools.py` and `_nodes_llm.py`.

### Two traps

- **Never bind a destructive tool to data as it stands.** With no interrupt node, the tool would run without approval. `test_agent_tool_registry.py` fails when data's tool list changes, but updating its expected list is enough to pass: no test found on 2026-12-24 rejects a destructive tool there.
- **Patching the registry in tests works differently for data.** Research and writing pass their own late lookup, for example `tool_registry_getter` `subgraphs/research_agent.py:614`. Data does not, so its shared routers read the factory module's `TOOL_REGISTRY`.

## Surfaces

| Surface | Role |
|---|---|
| `_builders.py` | builds and compiles all three |
| `subgraphs/*_agent.py` | configure one subgraph each |
| `backend/tests/` | import the generated routers by their old names |

## See

- Source: [`_factory.py`](../../../../backend/src/services/agent/subgraphs/_factory.py)
