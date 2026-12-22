---
name: agent-eval-run
description: Pick the Harbor agent-flow evals that cover a change to the NOUS LangGraph agent, check their prerequisites, and run them or report them as NOT RUN. Runs spend model and judge credits, so only the user starts it.
disable-model-invocation: true
argument-hint: "[task name, or empty to pick from the diff]"
---

# Agent eval run

Requested task: $ARGUMENTS

Canonical sources, read before running anything: `evals/README.md` (task
table and the `harbor run` command), `evals/AGENTS.md` (invalid patterns and
required workflow) and `evals/AGENT_FLOW_BASELINE.md` (scoring layers, gate
status, baseline rules). They win over this skill if they disagree.

## 1. Pick the tasks

If no task was named, map the diff to tasks:

```bash
base=$(git merge-base origin/develop HEAD)
{ git diff --name-only "$base"; git ls-files --others --exclude-standard; } | sort -u
```

`git diff "$base"` compares the base with the working tree, so the list
includes committed, staged and unstaged changes; `ls-files --others` adds
new untracked files. Read the whole list, not only `services/agent` and
`api/agent`: shared services that agent tools call count too. For example,
`backend/src/services/research_engine/project_access.py` backs the project
checks in `backend/src/services/agent/tool_helpers.py`, so a change there
goes to `agent-project-management-v1` and `agent-direct-project-action-v1`.

Match each changed node, tool or service to the capability column of the
task table in `evals/README.md`. For example: HITL and `interrupt()` changes
go to `agent-hitl-lifecycle-v1`; tenant checks to `agent-tenant-isolation-v1`;
stream cancel to `agent-stream-cancel-durability-v1` and
`agent-fast-path-cancel-v1`; KB retrieval to `agent-kb-retrieval-v1` and
`rag-retrieval-safety-grounding-v1`. Show the user the chosen tasks, why each
one, and its current gate status from `AGENT_FLOW_BASELINE.md`, before
running anything.

## 2. Check prerequisites

A run needs, per `evals/README.md`:

- the pinned Harbor version on `PATH` (`harbor --version`);
- Docker running, and the private production dependency image named in the
  task's `task.toml`, present locally or pullable;
- approved model credentials in the shell, and for judge-gated tasks the
  `HARBOR_JUDGE_*` variables. Check only that the variables are set
  (`[ -n "$HARBOR_JUDGE_ENDPOINT" ]`). Never print, log or ask for their
  values;
- for `agent-knowledge-graph-flow-v1`, the real `neo4j:5` container from
  its `environment/docker-compose.yaml`.

If any prerequisite is missing, stop and report the task as
`NOT RUN: <missing prerequisite>`. Never present a fixture read, a static
check or `tests/test.sh` run on the host as an eval result.

## 3. Run

Confirm the task list and the expected spend with the user, then run each
task with the exact `harbor run` command from `evals/README.md`, changing
only `--path` and `--job-name` (`<task>-<short sha>`). Keep `--jobs-dir
evals/jobs`. Run it in the background; trials take minutes.

## 4. Report

For each task:

- objective (Layer A), semantic (Layer B, or `N/A` where declared) and
  infrastructure verdicts, kept separate;
- an adapter, dependency, credential, timeout, judge or verifier failure is
  `infra-degraded`, not reward 0. Say it needs a retry;
- the revision that ran. Tasks pin `source_revision` (`run_agent.py`
  writes a fixed `SOURCE_REVISION`), while the image copies the current
  checkout's `backend/`. Compare `git rev-parse HEAD` with `source_revision`
  in the trial's `evidence.json`. On a mismatch, say the evidence names the
  pinned revision, not the code that ran, and report the real HEAD;
- the comparison with the recorded baseline only if the task digest,
  repository revision (the real HEAD, not the evidence label), harness
  digest and `env_flags` match it. Otherwise say the baseline does not
  apply and a new dated baseline is needed.

Never edit a source manifest or baseline, never commit anything under
`evals/jobs/`, and never weaken a verifier, fixture or probe to make a task
pass.
