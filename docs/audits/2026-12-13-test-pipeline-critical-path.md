# Test Pipeline critical path re-measurement, 2026-12-13

Read-only, dated follow-up to one finding of the [2026-11-13 project improvement audit](2026-11-13-project-improvement-audit.md) (Tests and CI table: "Critical path: 39 to 50 minutes on `develop` before #2104, 21 minutes on the one run after it. One sample"; fix "Re-measure after a week"). Written on `develop` @ `9571b2378`; the GitHub Actions data was collected on 2026-12-13 from 19:24Z (UTC). Nothing was changed: no workflow, CI setting, run, branch or code. Only read-only GET queries were made. This is a dated record: re-measure before acting on it.

[Audits index](README.md) · [Current engineering contracts](../engineering/README.md)

The earlier audit was published in [PR #2123](https://github.com/goodwiins/NOUS-Research-Assistant/pull/2123) and audited `develop` @ `8b8317c24`, the merge commit of [PR #2104](https://github.com/goodwiins/NOUS-Research-Assistant/pull/2104) ("shorten Test Pipeline critical path and add job timeouts").

## Result

| Measure | Value |
| --- | --- |
| Population (Test Pipeline runs on `develop` in the window) | 97 |
| Sample `n` (completed, successful, first-attempt push runs) | 62 |
| Min elapsed | 19.1 minutes |
| Median elapsed | 24.1 minutes |
| p90 elapsed | 33.3 minutes |
| Max elapsed | 49.6 minutes |
| Most frequent critical path | CI Plan → Lint Backend → Unit Tests → Resilience Tests → Release Gate (23 of 62 runs) |
| Slowest job on that critical path | **Unit Tests** (median 16.8 minutes) |

## Method and coverage

- **Workflow.** Test Pipeline, `.github/workflows/test-pipeline.yml`. On a push to `develop`, `ci-plan` selects the full profile, so every job runs.
- **Window.** `2026-12-06T00:00:00Z` (inclusive) to `2026-12-13T00:00:00Z` (exclusive), by run `created_at`: the 7 full UTC days before the measurement date. The window is applied on the client (jq) to the raw `created_at`. The API's `created` filter is only a wider prefilter (`2026-12-05..2026-12-13`).
- **Population.** Every Test Pipeline run with `head_branch == "develop"` and `created_at` in the window, for any event: 97 runs. The first was created at 2026-12-08T02:08:58Z and the last at 2026-12-12T23:51:25Z. The API returned no `develop` run created on 2026-12-06, 2026-12-07 or 2026-12-09.
- **Exclusions.** The rules apply in this order, and each run counts under the first rule that matches.

  | Rule | Reason | Count |
  | --- | --- | --- |
  | 1. `event != "push"` | Only push runs to `develop` are measured: a pull_request run can select fewer jobs, and a `workflow_dispatch` run is not a merge to `develop` | 0 |
  | 2. `status != "completed"` | A run still queued or in progress has no finish time | 0 |
  | 3. `conclusion == "failure"` | A failed run stops early or skips jobs, so its time is not a full pipeline | 15 |
  | 3. `conclusion == "cancelled"` | A cancelled run did not finish its jobs | 20 |
  | 4. `run_attempt > 1` | A re-run's `run_started_at` is the latest attempt's start, so its elapsed time is not one clean run | 0 |
  | **Total excluded** | | **35** |

  Population 97 = sample 62 + excluded 35. No other conclusion value occurred. The exclusions cluster in two bursts: 11 cancelled runs on 2026-12-10 between 07:52Z and 09:00Z, and 16 failed or cancelled runs on 2026-12-12 between 06:15Z and 12:35Z. The window's first two runs (2026-12-08T02:08:58Z and 2026-12-10T03:10:30Z) failed, so the sample covers 2026-12-10T07:41:07Z to 2026-12-12T23:51:25Z.
- **Run timing.** Elapsed minutes per run = `updated_at - run_started_at`, in seconds divided by 60. `updated_at` is the last update of the run record. For a completed run of attempt 1 that is its finish. The time includes job queueing (see [Limitations](#limitations)).
- **Statistics.** Minutes to one decimal, rounded half away from zero (jq `round`). The **median** is the middle value of the sorted sample, or for even n the mean of the two middle values. Here n = 62, so it is the mean of the 31st and 32nd values (1439 s and 1447 s, mean 1443 s = 24.05 minutes, shown as 24.1). The **p90** is **nearest-rank**: the value at rank `ceil(0.9 * n)` in ascending order. Here that is rank `ceil(0.9 * 62)` = 56.
- **Job timing.** For every sample run, its attempt-1 jobs come from the jobs API. Job duration = `completed_at - started_at`. Jobs with conclusion `skipped`, or with no `started_at` or `completed_at`, are left out (none were in this sample: all 16 jobs ran and succeeded in all 62 runs). Each integration shard counts as its own job, by its API name.
- **Critical path.** The jobs API has no `needs:` data, so the graph comes from `.github/workflows/test-pipeline.yml` at `9571b2378`:
  - CI Plan is the root.
  - Lightweight Checks, Lint Backend, Lint Frontend and Alembic Migration Check need CI Plan.
  - Unit Tests, Golden Replay, OpenAPI Contract Ratchet, Security Scan and Integration Tests (shard N/M) need Lint Backend.
  - Frontend Tests needs Lint Frontend.
  - Resilience Tests needs Unit Tests.
  - E2E Tests needs Integration Tests and Frontend Tests.
  - Release Gate needs every other job and always runs last.

  Each run's critical path starts at Release Gate. At each step it moves to the needed job that finished last (latest `completed_at`) among the jobs that ran. It stops at CI Plan.

## Representative runs

| Run | Role | Elapsed | `created_at` | Head |
| --- | --- | --- | --- | --- |
| [run 48713236119](https://github.com/goodwiins/NOUS-Research-Assistant/actions/runs/48713236119) | fastest | 19.1 minutes (1147 s) | 2026-12-11T04:26:26Z | `41467695b` |
| [run 48703527075](https://github.com/goodwiins/NOUS-Research-Assistant/actions/runs/48703527075) | median | 24.1 minutes (1447 s) | 2026-12-11T03:08:16Z | `8d4d662f4` |
| [run 48876550164](https://github.com/goodwiins/NOUS-Research-Assistant/actions/runs/48876550164) | slowest | 49.6 minutes (2978 s) | 2026-12-11T21:11:08Z | `91dc588cc` |
| [run 49022644704](https://github.com/goodwiins/NOUS-Research-Assistant/actions/runs/49022644704) | example of the most frequent critical path | 24.1 minutes (1447 s) | 2026-12-12T20:30:28Z | `ddee30bb4` |

The median run is the sample run whose elapsed time is closest to the median value (1443 s). Three runs are 4 s away (1439 s, 1447 s and 1447 s). The one with the earliest `created_at` is shown. The fastest, median and slowest runs all followed CI Plan → Lint Backend → Integration Tests (shard 1/3) → E2E Tests → Release Gate. Run 49022644704 is the sample run with Unit Tests on its critical path whose elapsed time is closest to the median. Its jobs API gives this walk. Release Gate (finished 20:54:35Z): its latest-finishing need is Resilience Tests (20:54:26Z), ahead of E2E Tests (20:51:26Z). Resilience Tests: its latest-finishing need is Unit Tests (20:51:06Z, started 20:32:13Z). Unit Tests: Lint Backend (20:32:11Z). Lint Backend: CI Plan (20:31:03Z).

## Job durations and critical path

Median job duration over the 62 sample runs, and the number of sample runs with the job on the critical path:

| Job | Median duration (minutes) | On critical path (runs of 62) |
| --- | --- | --- |
| Unit Tests | 16.8 | 23 |
| Integration Tests (shard 1/3) | 12.3 | 22 |
| Integration Tests (shard 3/3) | 11.9 | 16 |
| Integration Tests (shard 2/3) | 8.5 | 1 |
| Frontend Tests | 6.7 | 0 |
| E2E Tests | 5.7 | 39 |
| Resilience Tests | 3.0 | 23 |
| OpenAPI Contract Ratchet | 2.7 | 0 |
| Lint Frontend | 2.5 | 0 |
| Alembic Migration Check | 2.3 | 0 |
| Golden Replay | 1.8 | 0 |
| Lightweight Checks | 1.3 | 0 |
| Lint Backend | 1.3 | 62 |
| Security Scan | 0.7 | 0 |
| CI Plan | 0.5 | 62 |
| Release Gate | 0.1 | 62 |

Chains seen, most frequent first:

| Runs | Chain |
| --- | --- |
| 23 | CI Plan → Lint Backend → Unit Tests → Resilience Tests → Release Gate |
| 22 | CI Plan → Lint Backend → Integration Tests (shard 1/3) → E2E Tests → Release Gate |
| 16 | CI Plan → Lint Backend → Integration Tests (shard 3/3) → E2E Tests → Release Gate |
| 1 | CI Plan → Lint Backend → Integration Tests (shard 2/3) → E2E Tests → Release Gate |

- The chain seen most often is CI Plan → Lint Backend → Unit Tests → Resilience Tests → Release Gate (23 of 62 runs).
- The slowest job on the critical path, meaning the job with the largest median duration among the jobs on that chain, is **Unit Tests** (median 16.8 minutes).
- Observation: shards count as separate jobs here. Taken together, the three chains through an integration shard and E2E Tests account for 39 of 62 runs. The two branches into Release Gate are close: Unit Tests then Resilience Tests (medians 16.8 + 3.0 minutes) against Integration Tests (shard 1/3) then E2E Tests (12.3 + 5.7 minutes). Because the two branches are this close, the critical path switches between them from run to run. This is an observation, not a change proposal.

## Comparison with the earlier figures

The 2026-11-13 audit recorded **39 to 50** minutes on `develop` before #2104, and **21** minutes on the one run after it. It does not state how elapsed time was computed. Whether it used the same method as this document is **UNVERIFIED**.

- The median, 24.1 minutes, is 14.9 minutes below the lower end (39) of the earlier range and 25.9 minutes below its upper end (50).
- The p90, 33.3 minutes, is 5.7 minutes below the lower end of the earlier range and 16.7 minutes below its upper end.
- The median is 3.1 minutes above the 21-minute single sample. The p90 is 12.3 minutes above it.
- 3 of the 62 sample runs took 39 minutes or more. 6 took 21 minutes or less.

This measurement does not show what made any of these differences. Many things changed between the two measurements. `test-pipeline.yml` alone has 21 commits between `8b8317c24` (#2104) and the window end, 5 of them inside the window (2026-12-10 to 2026-12-12). Runner load, test suites and dependencies also changed. The workflow commits, from `git log` on `9571b2378` (command under [Reproducible commands](#reproducible-commands)):

| Commit | Committed | Subject |
| --- | --- | --- |
| `a8ca1999d` | 2026-12-12 | fix(research): ledger paid matrix work and deduplicate pending pairs [GOO-1056] (#2554) |
| `6e04f0d78` | 2026-12-11 | [GOO-1032] ci: pin E2E Tests to Ubuntu 24.04 (#2533) |
| `884c9454f` | 2026-12-11 | [GOO-1051] Auto-deploy green develop to the nous-home Mac mini (#2531) |
| `0357a8ac4` | 2026-12-10 | ci: remove the AWS release workflows (GOO-1044) (#2527) |
| `c329aacba` | 2026-12-10 | ci: pin PDF integration shards to Ubuntu 24.04 (#2477) |
| `e1a4f5fa8` | 2026-12-02 | ci(tests): deselect requires_postgres tests in the Unit Tests job (GOO-808) (#2456) |
| `d2744e404` | 2026-12-01 | ci: delete never-running Performance Tests job and update shard-test guard (#2428) |
| `6b8ebe611` | 2026-12-01 | ci: run the doc-snippet syntax check report-only in lightweight-checks on changed docs (#2416) |
| `a10dd62d0` | 2026-11-30 | ci(frontend): run credential-free response-layout, axe and csp-connect checks on PRs (#2354) |
| `cab3cb853` | 2026-11-24 | ci(test-pipeline): justify every failure escape and guard against uncommented ones (#2355) |
| `71cdd8271` | 2026-11-24 | Fail Trigger.dev gates on zero test files, widen their path list, check the enumerator (#2358) |
| `488dd8da9` | 2026-11-23 | [GOO-769] Run the lane's integration tests and catch conftest skip fixtures (#2319) |
| `c601c209b` | 2026-11-23 | [GOO-731][GOO-703] Run the tests on the local-database fixtures in the PostgreSQL lane (#2298) |
| `ad75a4e21` | 2026-11-23 | fix(trigger): type-check src/trigger in CI and fix its zod 4 errors (#2299) |
| `fd75e059b` | 2026-11-23 | [GOO-734] Keep page-URL secrets and search text out of Sentry session replay (#2277) |
| `1fafbbb06` | 2026-11-23 | ci: run the CSP image and artifact sharing browser checks, fix the stale revoke test (GOO-730) (#2270) |
| `7f5cb7769` | 2026-11-23 | [GOO-678] Make Trigger.dev tasks call backend routes that exist (#2245) |
| `d05780eec` | 2026-11-22 | [GOO-702] Run every PostgreSQL unit test in CI and fail when one skips (#2243) |
| `df06c620e` | 2026-11-21 | Address high-priority chat, dependency, and monitoring issues (#2189) |
| `41c15f730` | 2026-11-20 | ci: preserve Test Pipeline push runs for release promotion (#2172) |
| `9563a470a` | 2026-11-14 | chore: stop booting Qdrant in CI and drop qdrant-client (#2128) |

Dates are committer dates in UTC.

## Limitations

- **Queue time is inside elapsed time.** `run_started_at` is set when the run starts, not when its first job gets a runner. Across the sample, the median wait from `run_started_at` to the start of CI Plan is 3 s. But 11 of the 62 runs waited more than 5 minutes. The longest wait was 23.0 minutes, in [run 48564083848](https://github.com/goodwiins/NOUS-Research-Assistant/actions/runs/48564083848). The slowest run, 48876550164, started at 21:11:08Z, and its CI Plan job started at 21:33:40Z. This measurement does not separate runner queueing from waiting behind an earlier `develop` run in the workflow's concurrency group (**UNVERIFIED** which one applies).
- **Push runs only.** pull_request runs are not measured. Their CI plan can select fewer jobs, and their concurrency group cancels in-progress runs.
- **One week, and less in practice.** The window is one week, but the sample covers only 2026-12-10T07:41Z to 2026-12-12T23:51Z, because the window's first two runs (2026-12-08T02:08:58Z and 2026-12-10T03:10:30Z) failed.
- **The workflow changed before and during the window.** See [the commit list](#comparison-with-the-earlier-figures). Runs early and late in the window did not run the same workflow file.
- Job medians are taken per job over all sample runs. They do not add up to the run median, because jobs run in parallel and the run time also includes the wait between jobs.

## Reproducible commands

Run these from the repository root with `gh` signed in and `jq` 1.6 or later. They make GET requests only. They write their data under `tp-measure/` (untracked; delete it afterwards).

**Audit-time records.** The run listing returns each run's current record. A later re-run of a listed run changes its `run_attempt`, `conclusion`, `run_started_at` and `updated_at`. It does not change its `created_at`, so the population stays the same, but the exclusions, `n` and the statistics can change. Two checks protect a later replay:

- **Fingerprint.** At the measurement, the 97 window records from the listing had the fingerprint `966ff45f8824c5ba6b94f48318172aff96646df346dc7f4f8e5bf997426cbe6c` (command below). If a fresh listing gives the same value, its records are unchanged, and every number above repeats exactly. The audit-time records are kept outside the repository, with this fingerprint.
- **Attempt-1 replay.** If the fingerprint differs, rebuild `tp-measure/runs.json` from each run's attempt-1 record (`/actions/runs/<id>/attempts/1`), and then run the later blocks unchanged. A re-run adds a new attempt and leaves the attempt-1 record as it was. For example, pull_request [run 48937227266](https://github.com/goodwiins/NOUS-Research-Assistant/actions/runs/48937227266) was re-run on 2026-12-12, and its attempt-1 record still reports `failure`, from 05:37:50Z to 05:56:30Z. At the measurement, every population run was at attempt 1 (rule 4 matched 0 runs), so the attempt-1 records are the audit-time state. The replay also prints every population run that has a later attempt, with that attempt's `created_at`. Each one must be after the measurement (2026-12-13T19:24:56Z). In 11 of the 97 attempt-1 records, `created_at` or `updated_at` is 1 s later than in the listing. On the audit-time data, the replay gives the same output as the listing for every number in this document (checked). Its fingerprint at the measurement was `b38f3dc0fde0a68f02cee1757cac0ff0082d6ff0ed96dceae35cf2ad57b6da09`.

Only a run deleted after the measurement changes the replayed numbers.

List the runs (one GitHub API page holds 100 runs; `--paginate` fetches the rest), and print the fingerprint of the window records:

```bash
mkdir -p tp-measure/jobs
gh api --paginate \
  'repos/goodwiins/NOUS-Research-Assistant/actions/workflows/test-pipeline.yml/runs?branch=develop&created=2026-12-05..2026-12-13&per_page=100' \
  --jq '.workflow_runs[] | {id, event, status, conclusion, head_branch, head_sha, run_attempt, created_at, run_started_at, updated_at}' \
  | jq -s '.' > tp-measure/runs.json

# Fingerprint of the window records, sorted by run ID.
jq -S -c '[ .[] | select(.head_branch == "develop"
                         and .created_at >= "2026-12-06T00:00:00Z"
                         and .created_at < "2026-12-13T00:00:00Z") ] | sort_by(.id)' \
  tp-measure/runs.json | shasum -a 256
```

Replay only, when the fingerprint differs. Rebuild `tp-measure/runs.json` from the attempt-1 records, check that no run was re-run before the measurement, and print the replay fingerprint:

```bash
mkdir -p tp-measure/jobs
gh api --paginate \
  'repos/goodwiins/NOUS-Research-Assistant/actions/workflows/test-pipeline.yml/runs?branch=develop&created=2026-12-05..2026-12-13&per_page=100' \
  --jq '.workflow_runs[] | select(.head_branch == "develop"
          and .created_at >= "2026-12-06T00:00:00Z"
          and .created_at < "2026-12-13T00:00:00Z") | [.id, .run_attempt] | @tsv' \
  > tp-measure/ids.tsv
(
  set -o pipefail
  while read -r id attempt; do
    gh api "repos/goodwiins/NOUS-Research-Assistant/actions/runs/$id/attempts/1" \
      --jq '{id, event, status, conclusion, head_branch, head_sha, run_attempt, created_at, run_started_at, updated_at}' \
      || echo "FAILED: attempt-1 record of run $id" >&2
  done < tp-measure/ids.tsv | jq -s '.' > tp-measure/runs.json
)

# Population runs with a later attempt: each created_at printed here must be
# after 2026-12-13T19:24:56Z. No output means no run was re-run.
while read -r id attempt; do
  if [ "$attempt" -gt 1 ]; then
    gh api "repos/goodwiins/NOUS-Research-Assistant/actions/runs/$id/attempts/2" \
      --jq '[.id, .run_attempt, .created_at] | @tsv'
  fi
done < tp-measure/ids.tsv

# Record count (must equal the number of IDs) and the replay fingerprint.
wc -l < tp-measure/ids.tsv
jq 'length' tp-measure/runs.json
jq -S -c 'sort_by(.id)' tp-measure/runs.json | shasum -a 256
```

Apply the window and the exclusion rules, then print the population total, the exclusion counts and `n`:

```bash
jq '
  [ .[] | select(.head_branch == "develop"
                 and .created_at >= "2026-12-06T00:00:00Z"
                 and .created_at < "2026-12-13T00:00:00Z") ]
  | map(. + {excluded:
      (if .event != "push" then "1: event \(.event)"
       elif .status != "completed" then "2: status \(.status)"
       elif .conclusion != "success" then "3: conclusion \(.conclusion)"
       elif .run_attempt > 1 then "4: run_attempt > 1"
       else null end)})
' tp-measure/runs.json > tp-measure/classified.json

# Population total, the count of every rule (0 when it matched nothing),
# the rule 3 counts per conclusion, the total excluded and the sample count n.
jq 'def count($p): map(select((.excluded // "") | startswith($p))) | length;
    {total: length,
     "1: event != push": count("1:"),
     "2: status != completed": count("2:"),
     "3: conclusion != success": count("3:"),
     "3 by conclusion": (map(select((.excluded // "") | startswith("3:")))
                         | group_by(.conclusion)
                         | map({key: .[0].conclusion, value: length}) | from_entries),
     "4: run_attempt > 1": count("4:"),
     excluded: (map(select(.excluded != null)) | length),
     n: (map(select(.excluded == null)) | length)}' tp-measure/classified.json

# Every excluded run, oldest first.
jq -r '.[] | select(.excluded != null) | [.created_at, .excluded, .id] | @tsv' \
  tp-measure/classified.json | sort

# Population range, sample range, and population runs per day.
jq '{population: ([.[].created_at] | [min, max]),
     sample: ([.[] | select(.excluded == null) | .created_at] | [min, max]),
     per_day: (group_by(.created_at[0:10])
               | map({day: .[0].created_at[0:10], runs: length}))}' tp-measure/classified.json
```

Compute the elapsed times, the statistics and the representative runs:

```bash
# Elapsed time per sample run (seconds and minutes), sorted ascending.
jq '[ .[] | select(.excluded == null)
      | . + {elapsed_s: ((.updated_at | fromdateiso8601)
                         - (.run_started_at | fromdateiso8601))}
      | . + {elapsed_min: (.elapsed_s / 60)} ]
    | sort_by(.elapsed_s)' tp-measure/classified.json > tp-measure/sample.json

# n, min, median (mean of the two middle values for even n),
# p90 (nearest-rank: value at rank ceil(0.9 * n)) and max, in minutes.
jq '
  def r1: (. * 10 | round) / 10;
  map(.elapsed_s) as $v | ($v | length) as $n
  | (if $n % 2 == 1 then $v[($n - 1) / 2]
     else ($v[$n / 2 - 1] + $v[$n / 2]) / 2 end) as $med
  | {n: $n,
     min: ($v[0] / 60 | r1),
     median_s: $med,
     median: ($med / 60 | r1),
     p90_rank: ((0.9 * $n) | ceil),
     p90: ($v[((0.9 * $n) | ceil) - 1] / 60 | r1),
     max: ($v[-1] / 60 | r1)}' tp-measure/sample.json

# Fastest, median (closest to the median value, earlier created_at on a tie)
# and slowest sample runs.
jq '
  def r1: (. * 10 | round) / 10;
  map(.elapsed_s) as $v | ($v | length) as $n
  | (if $n % 2 == 1 then $v[($n - 1) / 2]
     else ($v[$n / 2 - 1] + $v[$n / 2]) / 2 end) as $med
  | {fastest: first,
     median: min_by([((.elapsed_s - $med) | fabs), .created_at]),
     slowest: last}
  | map_values({id, created_at, run_started_at, updated_at, elapsed_s,
                head_sha: .head_sha[0:9], elapsed_min: (.elapsed_min | r1)})
' tp-measure/sample.json

# Sample runs at or above 39 minutes, and at or below 21 minutes.
jq '{at_or_over_39: (map(select(.elapsed_s >= 39 * 60)) | length),
     at_or_under_21: (map(select(.elapsed_s <= 21 * 60)) | length)}' tp-measure/sample.json

# Check one run directly.
gh api repos/goodwiins/NOUS-Research-Assistant/actions/runs/48703527075 \
  --jq '[.run_started_at, .updated_at, .run_attempt, .conclusion]'
```

Fetch the attempt-1 jobs of every sample run, then check that every response is complete before you use it:

```bash
rm -f tp-measure/jobs/*.json
(
  set -o pipefail
  for id in $(jq -r '.[].id' tp-measure/sample.json); do
    gh api --paginate \
      "repos/goodwiins/NOUS-Research-Assistant/actions/runs/$id/attempts/1/jobs?per_page=100" \
      --jq '.jobs[] | {name, conclusion, started_at, completed_at}' \
      | jq -s '.' > "tp-measure/jobs/$id.json" \
      || echo "FAILED: jobs of run $id" >&2
  done
)

# One file per sample run, each with the full job list. At the measurement
# this printed {"sample_runs": 62, "files": 62, "min_jobs": 16, "max_jobs": 16}.
jq -s --slurpfile s tp-measure/sample.json \
  '{sample_runs: ($s[0] | length), files: length,
    min_jobs: (map(length) | min), max_jobs: (map(length) | max)}' \
  tp-measure/jobs/*.json
```

If a line starts with `FAILED`, or the counts differ, fetch again before you go on. A missing jobs response would otherwise give that run an empty critical path.

Walk the critical paths, then print the chains and the job table:

```bash
# Walk each run's critical path: from "Release Gate", step to the needed job
# that finished last among those that ran, until "CI Plan".
for f in tp-measure/jobs/*.json; do
  jq -c --arg id "$(basename "$f" .json)" '
    def grp: if startswith("Integration Tests") then "Integration Tests" else . end;
    def needs: {
      "Release Gate": ["CI Plan", "Lightweight Checks", "Lint Backend",
        "Lint Frontend", "Alembic Migration Check", "OpenAPI Contract Ratchet",
        "Unit Tests", "Golden Replay", "Integration Tests", "Resilience Tests",
        "Frontend Tests", "Security Scan", "E2E Tests"],
      "E2E Tests": ["CI Plan", "Integration Tests", "Frontend Tests"],
      "Resilience Tests": ["CI Plan", "Unit Tests"],
      "Frontend Tests": ["CI Plan", "Lint Frontend"],
      "Integration Tests": ["CI Plan", "Lint Backend"],
      "Unit Tests": ["CI Plan", "Lint Backend"],
      "Golden Replay": ["CI Plan", "Lint Backend"],
      "OpenAPI Contract Ratchet": ["CI Plan", "Lint Backend"],
      "Security Scan": ["CI Plan", "Lint Backend"],
      "Lightweight Checks": ["CI Plan"],
      "Lint Backend": ["CI Plan"],
      "Lint Frontend": ["CI Plan"],
      "Alembic Migration Check": ["CI Plan"]
    };
    [ .[] | select(.conclusion != "skipped"
                   and .started_at != null and .completed_at != null) ] as $ran
    | def cpwalk($cur):
        if $cur.name == "CI Plan" then [$cur.name]
        else
          needs[$cur.name | grp] as $want
          | ([ $ran[] | select(.name | grp | IN($want[])) ]
             | max_by(.completed_at)) as $next
          | [$cur.name] + (if $next == null then [] else cpwalk($next) end)
        end;
      {id: ($id | tonumber),
       path: ([ $ran[] | select(.name == "Release Gate") ] | first
              | if . == null then [] else cpwalk(.) end)}
  ' "$f"
done > tp-measure/critical-paths.jsonl

# Chains, most frequent first.
jq -s 'group_by(.path) | map({runs: length, path: .[0].path}) | sort_by(-.runs)' \
  tp-measure/critical-paths.jsonl

# Median duration per job (completed_at - started_at, skipped jobs left out)
# and the number of sample runs with the job on the critical path.
jq -s --slurpfile cp tp-measure/critical-paths.jsonl '
  def r1: (. * 10 | round) / 10;
  def median: sort | length as $n
    | if $n % 2 == 1 then .[($n - 1) / 2] else (.[$n / 2 - 1] + .[$n / 2]) / 2 end;
  [ .[][] | select(.conclusion != "skipped"
                   and .started_at != null and .completed_at != null)
    | {name, min: (((.completed_at | fromdateiso8601)
                    - (.started_at | fromdateiso8601)) / 60)} ]
  | group_by(.name)
  | map(.[0].name as $j
        | {job: $j, runs: length, median_min: (map(.min) | median | r1),
           on_critical_path: ([ $cp[] | select(any(.path[]; . == $j)) ] | length)})
  | sort_by(-.median_min)
' tp-measure/jobs/*.json
```

Find the example run of the most frequent chain, and show its jobs in finish order:

```bash
# The sample run with "Unit Tests" on its critical path whose elapsed time
# is closest to the sample median (earlier created_at on a tie).
jq --slurpfile cp tp-measure/critical-paths.jsonl '
  def r1: (. * 10 | round) / 10;
  map(.elapsed_s) as $v | ($v | length) as $n
  | (if $n % 2 == 1 then $v[($n - 1) / 2]
     else ($v[$n / 2 - 1] + $v[$n / 2]) / 2 end) as $med
  | [ $cp[] | select(any(.path[]; . == "Unit Tests")) | .id ] as $ids
  | map(select(.id | IN($ids[])))
  | min_by([((.elapsed_s - $med) | fabs), .created_at])
  | {id, created_at, head_sha: .head_sha[0:9], elapsed_min: (.elapsed_min | r1),
     path: (.id as $id | $cp[] | select(.id == $id) | .path)}
' tp-measure/sample.json

gh api --paginate \
  'repos/goodwiins/NOUS-Research-Assistant/actions/runs/49022644704/attempts/1/jobs?per_page=100' \
  --jq '.jobs[] | [.completed_at, .started_at, .conclusion, .name] | @tsv' | sort
```

Measure the wait before the first job:

```bash
# Wait from run_started_at to the start of "CI Plan", per sample run.
for f in tp-measure/jobs/*.json; do
  jq -c --arg id "$(basename "$f" .json)" \
    '{id: ($id | tonumber),
      ci_plan_started_at: (.[] | select(.name == "CI Plan") | .started_at)}' "$f"
done | jq -s --slurpfile s tp-measure/sample.json '
  def r1: (. * 10 | round) / 10;
  def median: sort | length as $n
    | if $n % 2 == 1 then .[($n - 1) / 2] else (.[$n / 2 - 1] + .[$n / 2]) / 2 end;
  map(.id as $id | .ci_plan_started_at as $c
      | $s[0][] | select(.id == $id)
      | {id, wait_s: (($c | fromdateiso8601) - (.run_started_at | fromdateiso8601))})
  | {median_wait_s: (map(.wait_s) | median),
     over_5_min: (map(select(.wait_s > 300)) | length),
     max: (max_by(.wait_s) | {id, wait_min: (.wait_s / 60 | r1)})}'
```

List the workflow commits between #2104 and the window end:

```bash
TZ=UTC git log --date=iso-strict-local --format='%h %cd %s' \
  --until=2026-12-13T00:00:00Z 8b8317c24..9571b2378 -- .github/workflows/test-pipeline.yml
```
