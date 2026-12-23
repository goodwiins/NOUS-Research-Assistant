# NOUS routing benchmark

From `backend/` with the development dependencies installed, run

```sh
ENVIRONMENT=testing LANGSMITH_TRACING=false LANGCHAIN_TRACING_V2=false \
  python -m tests.eval.routing_benchmark --report /tmp/nous-routing.json
```

The command exits with status 1 for a failed check. The JSON report includes
each case, prediction, expected decision, missing recording and failure.
The Golden Replay CI job runs the policy cases and the repository's broader
graph replay suite. CI needs no provider or LangSmith secrets for this job.

## How to interpret the scores

| Metric | Cases | Pass condition |
| --- | ---: | --- |
| `route_match` | 26 | The production routing policy selects Luna or the tool-capable graph as labeled. |
| `intent_match` | 24 | The compiled graph returns an allowed intent using recorded model outputs. |
| `tool_subset_match` | 17 | All required tools appear, including calls pending approval. An empty reference requires zero calls. |

Seven cases have no tool expectation and receive no tool score. Extra calls
are allowed when a nonempty subset is required. The retry fixture with prior
conversation history stays in local pytest. No recorded conversations or tool
arguments are uploaded. The experiment uses synthetic inputs and compact
predictions. A missing classifier recording may cause keyword fallback. Check
`missing_recordings` and the intent score comments before interpreting a pass.

These checks cover routing and intended tool selection. They do not measure
live model quality, evidence retrieval, citation accuracy or tool execution.
Run the existing live agent regression separately when evaluating model changes.

## Compare revisions in LangSmith

Use a clean commit and a development workspace profile with permission to
write datasets and experiments. The runtime tracing-only key cannot do this.
Run the following command once per revision.

```sh
env -u LANGSMITH_API_KEY -u LANGCHAIN_API_KEY \
  -u LANGSMITH_AGENT_ID -u LANGSMITH_AGENT_ENVIRONMENT \
  LANGSMITH_PROFILE=nous-aws LANGSMITH_ENDPOINT=https://aws.api.smith.langchain.com \
  ENVIRONMENT=testing LANGCHAIN_CALLBACKS_BACKGROUND=false \
  python -m tests.eval.routing_benchmark --publish --report /tmp/nous-routing.json
```

Open **Datasets & Experiments**, select **NOUS routing and tool use v1**,
then compare two experiments by case. Publishing creates a dataset only if
missing and validates every reference before running. To change the labels
or case set, review the changes and bump the dataset version in the runner.
Keep the dataset fixed for a before-and-after comparison. The runner executes
one example at a time because the replay fixture patches shared Python objects.
