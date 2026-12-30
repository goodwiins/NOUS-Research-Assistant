# NOUS Development evaluation

The twelve code checks run in the AWS LangSmith workspace on `nous-development`. They add no model calls. The existing four online model judges use the criteria in [rubrics.py](rubrics.py). The prompt history in LangSmith is authoritative. Publishing the code checks does not change prompts.

## Quick checks

Run from the repository root with Python 3.11 or later. The first two commands are offline. They do not require application dependencies.

```sh
python3 -m unittest discover -s backend/tests/eval/nous_dev
python3 backend/tests/eval/nous_dev/evaluate.py local
```

Calibration v2 tests the scoring code with synthetic inputs, candidate outputs and separately held verdicts. Local calibration also exercises each standalone function bundle. This measures evaluator agreement on known cases. It cannot establish the agent's accuracy or whether an external write actually committed.

## Read-only replay and configuration checks

Use an authenticated LangSmith CLI profile named `aws`. No new agent requests, tool executions, feedback writes or judge calls occur during replay. The program reports run IDs and verdict counts without printing conversations. It excludes marked synthetic runs. Select a small window containing graph and Luna runs. A window with 500 or more roots or non-graph model calls is rejected to prevent silent truncation.

```sh
python3 backend/tests/eval/nous_dev/evaluate.py verify-live
python3 backend/tests/eval/nous_dev/evaluate.py research --since 2026-12-23T06:15:30Z
python3 backend/tests/eval/nous_dev/evaluate.py replay --since 2026-12-23T06:15:30Z --audit original
# Set SINCE to a post-upgrade timestamp with recorded traffic on both routes.
python3 backend/tests/eval/nous_dev/evaluate.py replay --since "${SINCE:?Set a post-upgrade start time}" --audit current --fail-on-regression
```

The `verify-live` command verifies the twelve deployed functions and four judge rubrics against these files. Replace the timestamps with the start of the desired window. Allow LangSmith time to finish scoring. Use `original` for feedback coverage before the upgrade and `current` for traces created after it. A window containing only synthetic smoke checks cannot verify live coverage. Both modes recompute all twelve deterministic checks locally. Without `--audit` only the replay runs. Missing feedback on a completed turn and evaluator runtime errors fail the audit separately from answer mismatches. `--fail-on-regression` exits nonzero for any numeric zero on the new checks. An unscored case never counts as a pass.

Use `research` to audit nested LangGraph `research_subgraph` runs independently of the final parent response. It checks the final answer is present, verifies tool result order and checks project creation where applicable. It reports interrupts separately and fails if no recorded run completed. A `task` delegation needs a matching, nonempty result without an error status before the final answer. Use the separate Deep Agents runner below to verify the underlying tool and model calls on live traces.

| Metric | Evidence and boundary |
| --- | --- |
| Selected Page Scope | Compares zero-based selection endpoints with one-based physical pages, allowed pages and attachment IDs. |
| Exact Identifier and Source | Requires one unambiguous labeled value in complete excerpts. Compares the full literal and its exact source slot. |
| Citation References | Checks numbering and bounds. Semantic support remains a separate judge decision. |
| Tool Result Sequence | Checks ordered calls, result IDs, duplicates and explicit names within the latest turn. |
| Project Creation Consistency | Compares a single named project request with the tool arguments, confirmation, execution record and returned project ID. Cancellation must have no recorded creation. |
| Explicit Answer Constraints | Checks supported literal instructions, the most recent notebook label, acknowledgments and explicit paragraph constraints. |
| Luna Response Constraints | Uses the model child under the direct-chat root. Skips interrupted responses and ambiguous batches. Word counts use whitespace separation. |
| Plan Adherence | Share of planned tools the turn ran in planned order. A skipped step does not hide later ones. No plan is `not_applicable`. |
| No Tool Loop | Fails on two identical calls in a row or three in a turn. Fewer than two calls is `not_applicable`. |
| Terminates With Answer | Fails on a run error, a halt after a tool step or a blank answer. A turn that holds only the user message or waits for approval is `incomplete`. |
| Tool Execution Success | Share of executed tools without a reported error. Declined tools are left out. |
| Destructive Tool Confirmed | A tool that needs approval may only run after the user confirmed it. The trace keeps only the latest decision, so a turn with an earlier approved batch is `ambiguous_confirmation`. |

No check passes a turn because there was nothing to check. A turn that waits for approval has no final answer yet, so it is `incomplete`. Its resumed run is scored separately. Tool names in [checks.py](checks.py) are copies, because the evaluator sandbox cannot import the backend. `backend/tests/unit/evals/test_eval_tool_lists.py` fails if they differ from the tool registry.

These checks cover explicit forms in [calibration.py](calibration.py). Free-form answers continue to use the broader judges. Incomplete turns are separate from resumed answers. A non-applicable or unavailable verdict cannot certify correctness.

## Explicit writes to Development

`publish-checks` creates missing checks, verifies the saved code and scope and stops on drift. It never replaces an existing evaluator. Use `update-checks` for that. `publish-calibration` creates or verifies the versioned dataset, attaches the agreement evaluator, runs an experiment and waits for all verdicts. It writes one new experiment per invocation. Version the dataset for changed examples.

```sh
python3 backend/tests/eval/nous_dev/evaluate.py publish-checks
python3 backend/tests/eval/nous_dev/evaluate.py publish-calibration
```

### Change a check that is already live

Merge the code first, then run the update from `develop`. Without `--apply` the command prints the code differences and writes nothing.

```sh
python3 backend/tests/eval/nous_dev/evaluate.py update-checks
python3 backend/tests/eval/nous_dev/evaluate.py update-checks --apply ~/before-update.json
python3 backend/tests/eval/nous_dev/evaluate.py verify-live
```

`--apply` first saves the live code to the named new file. It then updates only the checks that differ. It never edits a rule, so filters and tracing settings stay as they are. It stops before any write if a rule is missing, duplicated or has another scope. To undo an update, restore that file:

```sh
python3 backend/tests/eval/nous_dev/evaluate.py update-checks --restore ~/before-update.json --apply ~/before-restore.json
```

Scores from before and after an update are not comparable. Start trends at the update time.

`NOUS Tool Call Validity` is no longer maintained here. `NOUS Tool Result Sequence` covers the same faults. Disable the old rule in LangSmith after the first update.

## Retry a code evaluator timeout

Use `python3 backend/tests/eval/nous_dev/retry_timeouts.py --run RUN_UUID` to preview matching timeouts. Repeat `--run` for up to 20 known runs. Add `--apply` to submit one transient backfill at a time. The command only retries unscored automatic code feedback marked `Code evaluator timed out` for the twelve checks here. It uses the currently deployed version. Review evaluator changes before retrying old runs.

The retry runs in LangSmith on the saved trace. It does not invoke the NOUS agent. After a successful result the command copies the verdict onto the original feedback ID, records the original timeout and retry ID in metadata, and reads it back. The separate retry row remains as evidence. The command stops on changed feedback, failed retries and a five-minute wait limit. Check pending jobs before repeating a timed-out command. This is an operator action. No new background service is installed.


## Live Deep Agents research in dev

The opt-in runner uses the backend's configured synthesis model and the NOUS arXiv service. The parent delegates to a paper reader with a read-only lookup over the case's public paper IDs. Scratch files stay in the default in-memory agent backend. Normal NOUS chat routing stays unchanged.

Before the parent answers, [grounding.py](grounding.py) supplies the original abstracts and citation labels in the model input. The saved task response remains available for inspection. The parent must distinguish claims supported by the abstract from interpretations and gaps. For search benchmarks, pass a per-invocation provider such as `lambda: search_payload(calls)` to `build_reader` with the NOUS research prompt. The search adapter preserves versioned IDs, titles, dates, original excerpts and matching queries. Titles identify papers. The prompt requires the parent to support research claims with abstract text. The raw search results remain in the tool trace. The lookup and search tools use the same handoff. Source availability does not guarantee that a claim is supported, so inspect the grounding and citation verdicts separately.

Run these commands from the repository root against the dev backend container. The environment is isolated from the backend interpreter and lasts until the container is replaced. Recreate it after a rebuild. No host API keys are copied. Each `run` makes billable model calls, reads real abstracts, and triggers the existing graph evaluators in `nous-development`. The prompts are authored test cases, so the roots carry `synthetic=true` and stay out of user-traffic replay.

```sh
suite=backend/tests/eval/nous_dev
container=nous-home-backend-1
docker exec "$container" sh -ec 'test "$ENVIRONMENT" = dev && test "$LANGSMITH_PROJECT" = nous-development' || exit 1
dir=$(docker exec "$container" mktemp -d /tmp/nous-deep.XXXXXX)
for file in checks.py calibration.py evaluate.py grounding.py deep_dev.py requirements-deep-dev.txt
do
    docker cp "$suite/$file" "$container:$dir/"
done
docker exec "$container" sh -ec '
    cd "$1"
    python -m venv --system-site-packages venv
    python -m pip list --format=freeze | grep -E "^(langgraph|langchain-core|langsmith|langchain-openai)==" > lc.txt
    venv/bin/python -m pip install -c lc.txt -r requirements-deep-dev.txt
    venv/bin/python -m pip check
' sh "$dir"
for question in retrieval compare limits
do
    docker exec "$container" "$dir/venv/bin/python" "$dir/deep_dev.py" run "$question"
done
```

Use the printed root IDs on the host with the AWS LangSmith CLI profile. Scoring can take several minutes. The read-only audit fails while any expected verdict is missing. Repeat the audit without rerunning the model.

```sh
python3 backend/tests/eval/nous_dev/deep_dev.py audit ROOT_ID_1 ROOT_ID_2 ROOT_ID_3
```

The audit verifies thread identity, successful delegation, model usage in both parent and child, a nested arXiv read that returned the cited excerpts, the exact structured evidence in the post-task parent model input, and citations for all selected papers. It reports inapplicable checks separately. Model judges assess semantic support. Three prompts provide smoke coverage only.

## Paired research benchmark

This measures synthesis under controlled retrieval. The 20 authored questions are the same eight comparisons, six dual-topic requests and six date windows as the open-search run. The dev arXiv service supplies the first two distinct eligible records in rank order, one per topic for dual requests. The full-abstract step fetches those exact versions in one batch and checks every title, submission timestamp and excerpt prefix. It keeps all search outcomes, including empty results. This changes benchmark inputs only. Every agent lookup returns that case's complete frozen set. The search log includes empty results and retries. Repeated lookups consume the four-attempt budget and never fetch papers again. A fifth attempt is logged and denied. This design cannot rank search strategies or measure live search latency.

Start with the isolated dev environment above and its shell variables. The host audit needs the AWS LangSmith profile and a Python environment with langchain-core. Use a fresh output directory. To repeat a comparison on the same inputs, reuse both `frozen.jsonl` and `sufficiency.jsonl` from that comparison and skip both collection steps and source grading. For a controlled comparison against an earlier excerpt run, use its original frozen file as `excerpts.jsonl`, skip the initial search command and regenerate sufficiency labels for the full abstracts. Agent runs, source grading and both answer grading passes make billable calls. The judges use three pinned private rubric versions, request short verdict justifications and treat the search as a requested operation. No online rules change.

```sh
set -eu
out=$(mktemp -d)
for module in freeze research_cases paired paired_judge
do
    docker cp "$suite/$module.py" "$container:$dir/"
done
docker exec "$container" "$dir/venv/bin/python" "$dir/freeze.py" > "$out/excerpts.jsonl"
docker exec -i "$container" "$dir/venv/bin/python" "$dir/freeze.py" --full-abstracts < "$out/excerpts.jsonl" > "$out/frozen.jsonl"
{ python3 "$suite/paired_judge.py" rubrics && cat "$out/frozen.jsonl"; } |
    docker exec -i "$container" "$dir/venv/bin/python" "$dir/paired_judge.py" sufficiency > "$out/sufficiency.jsonl"
docker exec -i "$container" "$dir/venv/bin/python" "$dir/paired.py" < "$out/frozen.jsonl" > "$out/runs.jsonl"
python3 "$suite/paired_audit.py" "$out/frozen.jsonl" < "$out/runs.jsonl" > "$out/verified.jsonl"
{ python3 "$suite/paired_judge.py" rubrics && cat "$out/runs.jsonl"; } |
    docker exec -i "$container" "$dir/venv/bin/python" "$dir/paired_judge.py" grade > "$out/verdicts.jsonl"
python3 "$suite/paired_report.py" "$out"
```

The audit requires 40 unique traces from one dev build. It compares tool results, search attempts, ancestry, final model inputs and token totals. For Deep Agents it also replays the handoff from the original task summary and checks that the replacement differs from that summary. If trace ingestion is incomplete, rerun the audit against the same saved runs.

The report returns pass counts and denominators for each grading pass. Only paired pass/fail verdicts count. Inapplicable fields are excluded for both agents, missing grades fail the report and disagreements remain visible. The answer judges independently grade 13 criteria twice. Use `excluding_sufficiency` to compare agents.

Sufficiency measures whether the supplied abstracts contain the facts needed to answer the whole question, even when a careful answer would acknowledge missing facts. Its judge sees only the question, versioned paper IDs, titles, dates and abstract text in stable order. One decision per unique question and evidence set is saved and shared by both agents and both passes. Missing, duplicated or stale decisions fail the report. Reuse this file to keep labels fixed across reruns. Regenerating it requests new model judgments.

The 14-criterion total and six evidence criteria include this shared decision for continuity. Count it once per question when assessing retrieval quality. Length and search-budget violations are separate from the judge scores. Treat the question as the unit of comparison. Repeated judgments and criteria on the same answer are correlated.

### Targeted full-paper comparison

Start with the complete full-abstract benchmark as `baseline` and a fresh `out`. Use the isolated dev interpreter and shell variables from the paired benchmark above. Keep the original questions, selected paper versions and full abstracts. Only cases with a failed source verdict trigger PDF downloads. All agents are run again, including the unchanged cases.

```sh
set -eu
out=$(mktemp -d)
docker cp "$suite/passages.py" "$container:$dir/"
docker exec "$container" mkdir -p "$dir/baseline"
for file in frozen.jsonl sufficiency.jsonl
do
    docker cp "$baseline/$file" "$container:$dir/baseline/"
done
docker exec "$container" "$dir/venv/bin/python" "$dir/passages.py" "$dir/baseline" "$dir/selection" > "$out/frozen.jsonl"
docker cp "$container:$dir/selection/controls.jsonl" "$out/sufficiency.jsonl"
docker cp "$container:$dir/selection/targets.jsonl" "$out/targets.jsonl"
{ python3 "$suite/paired_judge.py" rubrics && cat "$out/targets.jsonl"; } |
    docker exec -i "$container" "$dir/venv/bin/python" "$dir/paired_judge.py" sufficiency >> "$out/sufficiency.jsonl"
```

Continue with the `paired.py` invocation above, then audit and grade. Do not regenerate the frozen data or the combined source labels.

The selector ranks overlapping windows of up to 116 words from PDF body pages using terms from the question and a fixed list of related terms for each research aspect. It skips the first page, filters bibliography text and keeps at most one passage per page from the two highest-scoring pages. The frozen record retains the PDF digest and one-based page numbers. Both agents and both judges receive the same text and page numbers. The Deep Agents reader and parent are explicitly allowed to use passages on augmented cases. A missing or mismatched PDF or an empty selection fails the run. Passage coverage measures what these windows establish. A missing fact may still appear elsewhere in the paper.

### Four-way dev comparison

Run this in a disposable dev backend containing the direct-provider migration (tested with PR #2664 at `e62a4ec7b`). Use the isolated interpreter above and the same frozen public research questions and source labels for every arm. The Azure judge uses its own deployment even when the candidate runs on direct OpenAI. Keep dev Azure credentials available to the grading process. It never substitutes an agent model for the judge. The hybrid arm sends the authored research questions and supplied public paper evidence to Anthropic. Do not use private traces for this benchmark.

- `azure` runs the NOUS graph on the configured Azure GPT-5.6 Luna deployment.
- `direct` runs the same graph on direct GPT-6 Luna.
- `fast` runs Deep Agents with one GPT-6 Luna tool selection turn and one synthesis turn. Only the search tool is exposed to the model, and synthesis receives the original results.
- `hybrid` adds an intermediate Claude Sonnet 5.6 review of the same question and evidence. GPT-6 Luna sees the original records and the untrusted review notes.

Use a fresh output directory with `frozen.jsonl` and `sufficiency.jsonl` from the targeted comparison. Set `container` to the disposable backend, and `dir` to its isolated installation above. The runner makes billable requests. Provider overrides apply only to each invocation.

```sh
set -eu
for module in paired paired_judge grounding research_cases
do
    docker cp "$suite/$module.py" "$container:$dir/"
done
for arm in azure direct fast hybrid
do
    provider=openai
    if [ "$arm" = azure ]; then provider=configured; fi
    docker exec -i -e NOUS_LLM_PROVIDER="$provider" -e AGENT_FAST_PATH_PROVIDER="$provider" \
        -e OPENAI_AGENT_MODEL=gpt-6-luna "$container" "$dir/venv/bin/python" \
        "$dir/paired.py" --arm "$arm" < "$out/frozen.jsonl" > "$out/$arm.runs"
done
cat "$out/azure.runs" "$out/direct.runs" "$out/fast.runs" "$out/hybrid.runs" > "$out/runs.jsonl"
python3 "$suite/paired_audit.py" "$out/frozen.jsonl" --matrix < "$out/runs.jsonl" > "$out/verified.jsonl"
{ python3 "$suite/paired_judge.py" rubrics && cat "$out/runs.jsonl"; } |
    docker exec -i "$container" "$dir/venv/bin/python" "$dir/paired_judge.py" grade > "$out/verdicts.jsonl"
python3 "$suite/matrix_report.py" "$out"
```

If grading stops early, keep the original runs and partial verdicts. Retry just the missing judgments serially. The report rejects missing, duplicate or stale verdicts.

```sh
{ python3 "$suite/paired_judge.py" rubrics &&
  python3 -c 'import json, sys; print(json.dumps(list(map(json.loads, sys.stdin))))' < "$out/verdicts.jsonl" &&
  cat "$out/runs.jsonl"; } |
    docker exec -i "$container" "$dir/venv/bin/python" "$dir/paired_judge.py" grade --resume > "$out/recovered.jsonl"
cat "$out/recovered.jsonl" >> "$out/verdicts.jsonl"
python3 "$suite/matrix_report.py" "$out"
```

The score compares criteria applicable to all four arms in the same pass. Source sufficiency stays separate. Times cover agent invocation, including replayed tool calls. The estimate uses short-context standard list prices from [Azure](https://azure.microsoft.com/en-us/blog/gpt-5-6-now-available-in-microsoft-foundry/), [OpenAI](https://developers.openai.com/api/docs/pricing) and [Anthropic](https://platform.claude.com/docs/en/about-claude/pricing). It separates cache reads, writes and ordinary input, assumes the default short cache duration, and counts output including reasoning. It excludes judging, initial retrieval, unsuccessful attempts and infrastructure. Compare with actual account billing before budgeting.

### Live research candidate in isolated dev

The default for [candidate.py](candidate.py) is the two-turn Deep Agents workflow on direct GPT-6 Luna. For an additional Claude Sonnet 5.6 evidence review, append `--claude-review` to the command. This explicitly shares the question and the retrieved papers with Anthropic. Use only public research questions approved for the selected providers. Normal NOUS chat, background workers and the original paired benchmark keep their existing routing.

Use a disposable backend with the direct-provider migration and the isolated Python environment described above. The command reads one question from standard input, performs live public searches and writes a JSON result with the dev trace ID. Model calls are billable.

```sh
for module in candidate grounding deep_dev checks calibration evaluate
do
    docker cp "$suite/$module.py" "$container:$dir/"
done
echo 'Search arXiv across all years for retrieval augmented generation. Compare two papers on how they select evidence and cite their versioned IDs.' |
    docker exec -i -e NOUS_LLM_PROVIDER=openai -e OPENAI_AGENT_MODEL=gpt-6-luna \
      "$container" "$dir/venv/bin/python" "$dir/candidate.py"
```

The live adapter limits research to four search attempts, including retries. It retrieves full abstracts by ID and checks the arXiv version, date window and category constraints. An unversioned OpenAlex hit is resolved to the version returned by arXiv. Citation IDs must exist in the returned records. The optional reviewer sees all distinct results for the current question. The runner rejects failed tool results and truncated answers. It does not select PDF passages or certify that each claim follows from its cited paper.

For frozen results, `matrix_report.py` also reports six content criteria, per-question comparisons against direct NOUS, grading disagreements, search scope, exact ID sets and a literal quote diagnostic. The diagnostic compares quoted spans of at least three words to supplied titles, abstracts and passages with case, whitespace and terminal punctuation normalization. It cannot verify attribution. Scope checks validate distinct query counts and date arguments, not semantic query relevance. The frozen runner logs failed attempts to stderr. Preserve that log when retrying and keep failure costs separate. Record results as a single-run workflow comparison. For performance decisions, warm up each route and repeat with rotating arm order before attributing speedups to a model or architecture.

### Optional Deep Agents path in NOUS research chat

Use an isolated backend with public questions. Install the pinned
[overlay](requirements-deep-dev.txt) in the virtual environment that launches
the **chat process**. Installing it only for the benchmark CLI leaves the
server on the standard path. Preserve the backend versions of LangGraph,
LangChain Core, LangSmith and LangChain OpenAI as described above.

Set these variables only on the disposable dev instance. Direct provider mode
also affects other requests on that instance.

```sh
export ENVIRONMENT=dev NOUS_LLM_PROVIDER=openai OPENAI_AGENT_MODEL=gpt-6-luna
export AGENT_DEEP_RESEARCH_ENABLED=true
```

Start a fresh, unscoped chat and ask “Search arXiv for recent papers on
sentence embeddings. Explain two results and cite the evidence.” Look for
two `deep_research` model steps and one ordinary NOUS `search_arxiv` execution.
Inspect the final message metadata for `deep_research` and `arxiv_checked`.
The server flag defaults to false. Turn it off and restart the instance to
return all requests to the standard path.

The reader handles only explicit standalone arXiv requests on the research
branch. The direct listing and exact title shortcuts keep precedence.
Automatic user memory recall does not disqualify a standalone search. Only
the current question, tool call and result are sent to the reader. Requests
referencing saved preferences or prior conversations, attachments, project
context, model overrides and follow-ups use NOUS.
For a cited answer, check for `arxiv_quotes_verified=true`. The reader cites
one paper per line with double-quoted evidence. NOUS withholds the answer
if a quotation does not match that paper's abstract excerpt after whitespace
normalization. A response without citations or quotes has no quote verdict.
The reader gets at most half of the model step timeout, and a
fallback uses what remains.
The outer graph controls tool access, execution, interrupts, and the final
citation check. A missing overlay, unsupported action or reader error falls
back to the normal research node. The reader receives the existing chat
search payload, which can contain excerpts. Frozen full-abstract benchmarks
measure synthesis under controlled evidence and exclude live search latency.

### Mac mini dev image

The nous-home Compose build reads `AGENT_DEEP_RESEARCH_ENABLED` from its
environment file. The default is false. When enabled, the build installs
the reader pins and their [additional dependencies](../../../requirements-deep-home.txt)
under `/opt/nous-deep`. Only the backend service selects that Python user site.
The image build checks the combined dependency set and reader imports.
Rebuild and recreate through the home deployer after changing the flag.

The runtime still requires dev, the direct OpenAI provider, and GPT-6 Luna.
The provider setting also routes ordinary chat and background generation.
Confirm that scope before changing it on a shared instance. Disabling the
reader alone leaves provider routing unchanged.
