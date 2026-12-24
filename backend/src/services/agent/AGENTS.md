# AGENTS.md

Guidance for the LangGraph agent package. The repository-root and `backend/`
`AGENTS.md` files still apply.

## Start here

Open the [agent graph map](../../../../docs/CODEMAPS/agent/README.md) and pick
the card for what you are changing. Each card lists what the change hits, what
it does not hit, and the tests to run. One or two cards is normally enough.

The agent rules are in [gotchas](../../../../docs/engineering/gotchas.md),
section "Agent (LangGraph)". What each file does is in the [README](README.md).

## Before you edit

- `_builders.py` builds the graph. `graph.py` only re-exports names, apart from
  a few helpers.
- The main path and the three subgraphs have separate routers and separate
  approval steps. Check whether your change belongs in both.
- `tools.py` describes tools to the model. `tools_impl.py` runs them.
- `subgraphs/AGENTS_*.md` are prompts that the model reads at run time. Editing
  one changes how the product behaves.

## When you finish

If a card no longer matches the code, correct the card in the same change.
