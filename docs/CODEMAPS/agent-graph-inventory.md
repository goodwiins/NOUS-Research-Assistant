# Agent graph: inventory

- **Status:** dated record of what was read on 2026-12-24. All 11 proposed cards are now written: see the [agent graph map](agent/README.md).
- **Read at:** `develop` @ `242a47f57`, 2026-12-24. Line numbers are only valid at that commit.
- **Amended 2026-12-29:** a step was added before the approval pause. The record below is unchanged; see [the amendment](#amendment-2026-12-29-step-before-the-approval-pause).
- **Method:** slice 0 of the "System map" form in [icm-architect](https://github.com/RinDig/icm-architect): list the nouns and verbs, mark what is live, propose a small map, then stop for approval before writing cards.
- **How it was read:** source and import analysis only. No tests, graph runs or traces.
- **Path rule:** a bare file name is in `backend/src/services/agent/`. `api/`, `tasks/`, `models/`, `shared/` and `services/` paths are in `backend/src/`. Anything else is from the repository root.

Universe labels: **live** = in force; **leftover** = present, but not the main path; **ghost** = named or filed, but not wired.

## 1. What is here

| Area | Size | Role |
|---|---|---|
| `backend/src/services/agent/` | 73 Python files (71 modules, 2 `__init__.py`), 41,215 lines | the subject |
| `backend/src/api/agent/` | 7 Python files | HTTP and SSE entry |
| `tasks/agent_run_tasks.py` | 682 lines | queued entry and stale-run sweep |
| `models/agent_*.py` | 6 files, 7 tables | durable run, event, approval and tool records |

Three files hold 28% of the agent package: `tools_impl.py` (5,792 lines), `agent_execution_service.py` (3,979) and `tool_actions.py` (1,909). Outside the package, `api/agent/streaming.py` has 5,294 lines.

In the last 30 days, 41 commits touched the agent service or agent API. The most changed files were `tools_impl.py` (9), then `agent_execution_service.py`, `api/agent/streaming.py` and `api/agent/execute.py` (8 each).

### Existing orientation

| File | Role | State |
|---|---|---|
| root `CLAUDE.md`, "Agent" section | catalog | short; its flow matches the code |
| `backend/src/services/agent/README.md` | catalog | maintained, with one stale limit (section 6) |
| `backend/src/services/agent/subgraphs/README.md` | catalog | tool lists are incomplete (section 6) |
| `docs/CODEMAPS/AGENT.md` | catalog | was mostly out of date (section 6); now a pointer |
| `docs/architecture/agent-chat-workflow.md` | catalog | partly out of date (section 6) |
| `docs/engineering/gotchas.md` | contract | canonical agent rules |
| `.claude/agents/langgraph-invariant-reviewer.md` | contract | eight reviewer invariants |
| `subgraphs/AGENTS_research.md`, `AGENTS_writing.md`, `AGENTS_data.md` | factory | runtime role prompts, **not** contributor guides |

## 2. Nouns

| Noun | Source of truth | Universe | Why an editor asks about it |
|---|---|---|---|
| Main graph | `build_agent_graph` `_builders.py:176` | live | 9 nodes plus 3 compiled subgraphs |
| Compiled graph cache | `_COMPILED_GRAPH_CACHE` `_builders.py:320` | live | one compile per checkpointer and store pair |
| Specialist subgraph | `make_specialist_subgraph` `subgraphs/_factory.py:133` | live | one factory makes research, writing and data |
| Agent state | `AgentState` `state.py:15` | live | read by every node and saved in checkpoints |
| Per-turn reset | `turn_reset_fields` `runtime_snapshot.py:55` | live | one of three reset places: see [Turn reset](agent/topology/turn-reset.md) |
| Tool registry | `TOOL_REGISTRY` `tools.py:555` | live | binding, routing, approval and retry policy |
| Tool descriptor | `ToolDescriptor` `tool_registry.py:57` | live | one record per tool |
| Tool projection | `runtime_tool_descriptors` `tool_registry.py:343` | live | the tools a turn may really use |
| Tool implementation | `execute_tool` `tools_impl.py:1659` | live | turns ids into a session and user, then runs |
| Runtime snapshot | `RuntimeSnapshot` `runtime_snapshot.py:44` | live | freezes tools and skills for one turn |
| Tool operation | `ToolOperationKey` `tool_operations.py:64` | live | stops one mutation from running twice |
| Approval receipt | `PendingApproval` `confirmation_service.py:27` | live | ties a yes to one exact action |
| Durable run | `AgentRun` `models/agent_run.py:69` | live | written by the run, submission and handoff services |
| Run event | `append_event` `run_event_store.py:132` | live | append-only ledger, shared with the harness |
| Job record | `set_job` `job_store.py:596` | live | Redis state for polling clients |
| Stream event | `AgentStreamEvent` `shared/enums.py:297` | live | wire names the frontend switches on |
| Checkpointer | `get_checkpointer` `checkpointer.py:51` | live | conversation state between turns |
| Identity ledger | `IdentityRecord` `identity_ledger.py:103` | live | evidence of seen ids, never authorization |
| Graph facade | `_build_llm` `graph.py:134` | live | see the name collisions below |
| Jobs seam | `_run_agent_graph` `api/agent/jobs.py:46` | leftover | re-export only; one test uses it, no source module does |
| Tool receipt | `AgentToolReceipt` `models/agent_tool_receipt.py:21` | ghost | model and table exist; no writer or reader found in `backend/src` |

### Name collisions

- **`graph.py` is not the graph.** `_builders.py` builds it. `graph.py` re-exports names, but it also owns `_build_llm` and its client cache. `backend/langgraph.json` still points at `graph.py`.
- **"Data" is `knowledge_graph`.** The intent is `knowledge_graph`; the subgraph, file and node prefix are `data`. See `route_by_intent` `_nodes_classify.py:389`.
- **"General" is not a subgraph.** It is the main graph's own planner, model and tool loop.
- **`rag_node`, `intent_classifier_node` and `memory_retrieval_node` are not graph nodes.** The first and last run inside `preprocessing_node`, as does the classifier's inner function, `_classify_core`.
- **`evidence.py`, `execution_evidence.py` and `retrieval_provenance.py`** are three different things.
- **`tool_actions.py` is not the chat approval path.** It guards mutations requested through a harness. Chat approval uses `interrupt_node`.

## 3. Verbs

| Movement | Path through the code | Universe |
|---|---|---|
| Stream a turn | `stream_agent` `api/agent/execute.py:1137` to `stream_event_generator` `api/agent/streaming.py:2141` | live, main chat path |
| Skip the graph | `classify_fast_path_turn` `fast_path.py:87` to `_stream_luna_fast_path` `api/agent/streaming.py:465` | live |
| Run a job turn | `execute_agent` `api/agent/execute.py:574` to `_run_agent_graph` `agent_execution_service.py:2958` | live |
| Run a queued job | `_celery_dispatch` `api/agent/execute.py:387` to `run_agent_job` `tasks/agent_run_tasks.py:370` | optional; `AGENT_DISPATCH_BACKEND` defaults to `background` in code. The live setting was not checked |
| Prepare a turn | `preprocessing_node` `_nodes_classify.py:222`: retrieval, intent and memory in parallel | live |
| Route by intent | `route_by_intent` `_nodes_classify.py:389` | live |
| Run tools | `tool_node` `_nodes_tools.py:945` or `make_filtered_tool_node` `_nodes_tools.py:1166` | live |
| Pause for approval | `interrupt_node` `_nodes_tools.py:315`, plus the factory's own version | live |
| Resume from a stream | `stream_confirm_event_generator` `api/agent/streaming.py:3846` | live |
| Resume from a job | `_resume_agent_graph` `agent_execution_service.py:3427` | live |
| Compact, reflect, save | `make_compactor_node` `compactor.py:382`, `make_reflection_gate` `reflection.py:1213`, `memory_save_node` `_nodes_memory.py:345` | live |
| Sweep stale runs | `sweep_stale_agent_runs` `tasks/agent_run_tasks.py:669` | live |

### Topology in short

```text
preprocessing_node
  research | writing | knowledge_graph  -> specialist subgraph -> memory_save_node -> END
  anything else -> planner_node -> llm_node
      tool_node -> compactor_node -> llm_node              (6 loops at most)
      interrupt_node -> tool_node | reflection_gate
      force_synthesis_node -> reflection_gate
      reflection_gate -> memory_save_node | llm_node       (2 revisions at most)
```

Early exits: a capability limit found by the planner or tool node, and a finished draft response, go straight to `memory_save_node`.

| Limit | Value | Where |
|---|---|---|
| Main tool loops | 6 | `MAX_TOOL_LOOPS` `_builders.py:70` |
| Research tool loops | 5 | `MAX_RESEARCH_TOOL_LOOPS` `subgraphs/research_agent.py:44` |
| Writing tool loops | 8 | `MAX_WRITING_TOOL_LOOPS` `subgraphs/writing_agent.py:42` |
| Data tool loops | 8 | `MAX_DATA_TOOL_LOOPS` `subgraphs/data_agent.py:39` |
| Errors in one turn | 3 | `MAX_ERRORS` `_builders.py:71` |
| Graph steps | 50 | `RECURSION_LIMIT` `_builders.py:80` |

## 4. Change impact seeds

First order only. These are inventory notes, not verified cards.

| If you change | It hits | It does not hit |
|---|---|---|
| A node or edge in `_builders.py` | `test_agent_graph_topology.py`; saved checkpoints paused at that node | the three subgraphs' inner wiring |
| `subgraphs/_factory.py` | research, writing **and** data | the main path, which has its own copies of the router, interrupt and synthesis logic |
| A field in `AgentState` | both turn builders (`api/agent/streaming.py`, `agent_execution_service.py`), both reset lists, old checkpoints | the wire format, unless an event exposes the field |
| Tool descriptor metadata | the registry hash; paused turns with an older snapshot then get **no** tools, by design | the tool's implementation |
| A tool's `DESTRUCTIVE` tag | approval routing in the main graph, research and writing | the data subgraph, which has **no interrupt node** |
| `AgentStreamEvent` | `frontend/src/services/agentChatService.ts`, resume replay | `agent_run_events`, which uses `RunEventType` |
| `graph.py` exports or `_build_llm` | 81 backend test files name this module; 107 patch strings target its `compile_agent_graph` | graph topology |
| `subgraphs/AGENTS_*.md` | live model prompts, and `backend/scripts/check_agent_role_assets.py` | contributor guidance |

The interrupt gap in the data subgraph is the sharpest edge here. `tools.py` records it in a comment: a destructive tool bound to data would run with no confirmation.

### What points in from outside

- `backend/langgraph.json`: `graph.py:create_graph`.
- `src/trigger/agent/execute-agent.ts`: calls `/api/v1/agent/execute`.
- `frontend/src/services/agentChatService.ts`: stream, resume, execute, jobs, confirm and threads endpoints.
- `deployment/nous-home/deploy.sh`: runs `src.services.agent.langgraph_schema`.
- `backend/scripts/check_coverage_ratchet.py`: per-file coverage floors, keyed by path.
- `codecov.yml`: agent path filter.
- `evals/agent-*/environment/run_agent.py`: import agent modules directly.
- `services/harness/`, `services/integrations/` and `services/compat/`: import run, event, submission and tool modules.

**For the owner:** nothing in the tree can show other consumers, such as dashboards, saved trace filters, scheduled jobs or scripts in other repositories. Please list any that name a graph node, a tool or a file path.

## 5. Every module, by cluster

| Cluster | Modules |
|---|---|
| Topology | `_builders`, `graph`, `state`, `subgraphs/_factory`, `subgraphs/research_agent`, `subgraphs/writing_agent`, `subgraphs/data_agent`, `subgraphs/agents_md_loader`, `visualization` |
| Turn preparation | `_nodes_classify`, `classifier`, `typesafe_classifier`, `_nodes_rag`, `retrieval_provenance`, `pdf_identifier`, `fast_path`, `runtime_snapshot`, `branch_history` |
| Model turn | `_nodes_llm`, `_prompts`, `runtime_context`, `llm_factory`, `reasoning`, `planner`, `compactor`, `reflection`, `arxiv_citations`, `capability_terminal`, `_sanitize` |
| Tools and approval | `tools`, `tools_impl`, `_tools_kg`, `_tools_external_db`, `_tools_paper_search`, `tool_registry`, `tool_helpers`, `tool_session`, `tool_dedupe`, `tool_deadline`, `tool_operations`, `tool_actions`, `_tool_limits`, `_nodes_tools`, `confirmation_service`, `evidence`, `execution_evidence`, `code_sandbox_access` |
| Run lifecycle | `agent_execution_service`, `agent_run_service`, `agent_submission_service`, `job_store`, `run_event_store`, `run_event_types`, `stream_buffer`, `actor_access`, `schemas`, `chat_presentation_types` |
| Persistence and memory | `checkpointer`, `langgraph_schema`, `_pool_utils`, `memory`, `memory_store`, `_nodes_memory`, `identity_ledger`, `iteration_ledger` |
| Cross-cutting | `observability`, `trace_metadata`, `error_recovery`, `_errors`, `_pii_redact`, `_uuid` |

No whole module looks dead: each is imported by other source or run as a command. This does not prove that every function is used.

## 6. Where existing docs disagree with the code

This table records what was found on 2026-12-24. The same change that added the cards also corrected every row: `docs/CODEMAPS/AGENT.md` is now a pointer, and the other four documents were edited.

| Doc | Says | Code at this commit |
|---|---|---|
| `README.md` in the agent package | main loop limit is 4 | 6, `MAX_TOOL_LOOPS` `_builders.py:70` |
| `subgraphs/README.md` | research has 8 tools | the registry also binds `create_project_note` and `execute_code` |
| `subgraphs/README.md` | writing has 8 tools, data has 7 | writing binds 17, data binds 9 |
| `docs/CODEMAPS/AGENT.md` | `rag_node`, then a classifier node, then a `general_subgraph` | one parallel `preprocessing_node`; no general subgraph |
| `docs/CODEMAPS/AGENT.md` | research limit 8, general limit 10 | 5 and 6 |
| `docs/CODEMAPS/AGENT.md` | nine tool names such as `arxiv_search` and `kg_query` | none of the nine is registered |
| `docs/CODEMAPS/AGENT.md` | stream event `interrupt` | `CONFIRMATION` `shared/enums.py:327` and `APPROVAL_REQUIRED` `shared/enums.py:328` |
| `docs/CODEMAPS/AGENT.md` | reflection is off by default | wired into the main graph and every subgraph; it skips some intents |
| `docs/architecture/agent-chat-workflow.md` | tool loop limit is 10 | 6, 5, 8 and 8 |
| `docs/engineering/gotchas.md` | destructive tool `create_note` | registered as `create_project_note` |

## 7. Proposed map

Three clusters, 11 cards in all, are written. The other clusters wait until these prove useful.

```text
docs/CODEMAPS/agent/
  README.md    entry, name collisions, and "changing X? open these cards"
  topology/    main-graph, specialist-subgraph, agent-state, turn-reset
  tools/       tool-registry, tool-projection, approval-gate, tool-operation
  runs/        durable-run, stream-event, checkpointer
```

The entry file is `README.md`, not the `AGENTS.md` that icm-architect suggests, because `AGENTS.md` files in this repository hold editing rules for a directory. Process cards wait until the object cards exist.

**Keeping it honest:** cards cite symbols first and line numbers second, because 41 commits in 30 days will move lines. A small check that each cited symbol still exists in its cited file would catch most drift. It would not catch a wrong claim.

## 8. Decisions

- **Decided 2026-12-24:** topology comes first, and the new map replaces `docs/CODEMAPS/AGENT.md`.
- **Open:** which consumers outside this repository depend on node names, tool names or file paths?

## Amendment, 2026-12-29: step before the approval pause

Sections above describe `242a47f57`. This change came later:

- **New module:** `prior_failure.py`, live, in the "Tools and approval" group. It adds one file and one module to the counts in section 1.
- **New nodes:** `prior_failure_node` in the main graph, which now has 10 nodes plus 3 compiled subgraphs, and `research_prior_failure_node` and `writing_prior_failure_node`. The data subgraph has none, because it has no pause.
- **New verb:** answer a repeat of an earlier failure before asking for approval, `make_prior_failure_node` `prior_failure.py:126`.

```text
llm_node           -> tool_node | prior_failure_node | force_synthesis_node | reflection_gate
prior_failure_node -> interrupt_node | compactor_node
interrupt_node     -> tool_node | reflection_gate
```

Research and writing have the same edges, with their prefix. The current description is in [Approval gate](agent/tools/approval-gate.md) and [Main graph](agent/topology/main-graph.md).
