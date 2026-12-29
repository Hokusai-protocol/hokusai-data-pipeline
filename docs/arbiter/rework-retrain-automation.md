# Automatic Rework Risk retraining

The scan server checks daily at 08:00 UTC. A new verified snapshot triggers a run when
eligible training repos increase by at least 50% since the last completed training,
or three calendar months have elapsed. A missed calendar check runs after boot.
The dispatcher uses the free tier and pauses after two consecutive completed runs
each improving capture over the live model by less than 0.50 percentage points.

## Deployment dependencies

- The monthly timer publishes an immutable cumulative public snapshot under
  `/data/rework-training/monthly-snapshots/<snapshot_id>` and atomically updates
  `latest` after verification. Each maturity window retains its own outcome
  cutoff and corpus path. The dispatcher reads `training-verification.json`
  and checks the SHA-256 digests of `primary-train.parquet` and
  `holdout-evaluation-private.parquet`. The primary view's repo count must cover the
  complete, deduplicated training pool.
- The recurrent service uses `deploy/rework-retrain-launcher`. It accepts `--snapshot`,
  `--run-dir`, and `--tier free`. It trains from the base model, resumes from the
  same run directory after an interruption, and stops successfully only after
  publishing the versioned `result.json` from the paired evaluation below.
  A free training run can finish while the scheduler still holds its snapshot
  pending for evaluation. Each subsequent paid evaluation needs its own
  `paid-approval.json` in that run directory with `snapshot_id`, `cap_usd`,
  `incumbent_manifest`, and `incumbent_manifest_sha256`.
- The trainer reads its Tinker key from Secrets Manager. The notification timer
  publishes aggregate failure, pause, and completion signals in the existing
  `Hokusai/ReworkScan` CloudWatch namespace. The two retraining alarms use the
  scan server's existing SNS alert destination.
- The first-run resume timer checks whether the original training process is
  still active before reopening its checkpoint directory. The recurring
  launcher preserves each future run under the pinned snapshot ID.

The initial cycle waits for the verified first comparison and uses it to seed
`/data/rework-training/state.json`. The first comparison publishes only the
approved holdout evaluation, with its own $100 cap on the scan server. The
first run reserves one cent of that amount for the synthetic scorer smoke test
and caps holdout scoring at $99.99. The approval does not carry into later
runs or forward benchmarks.

The state file records the candidate snapshot before launching and advances after
reading the completed evaluation. Retries use the same snapshot and run directory
even if a newer snapshot appears. A filesystem lock protects the launch against
overlapping invocations.

## PRs from contributing repos

Repos can let us train on their PRs (HOK-3646, switched off). They join a run only if
they were exported for its snapshot id before it starts, and `REWORK_TRAINING_BUCKET`
is set for the service, for example in `first-comparison.env`. Otherwise a run
trains on public repos only. See [training grants](rework-training-grants.md).

## Paired evaluation record

Run the offline evaluator after choosing the candidate on the common validation
set and rescoring both model versions on the same frozen holdout. It accepts only
scores from the tier and scoring session pinned in the comparison plan.

```sh
python -m scripts.arbiter.rework_retrain_evaluate \
  --snapshot "$SNAPSHOT" --plan "$PLAN" --benchmark "$BENCHMARK" \
  --incumbent "$INCUMBENT_SCORES" --candidate "$CANDIDATE_SCORES" \
  --out "$RUN/result.json"
```

- The private benchmark Parquet has `id`, `repo`, `pr_number`, `cohort`
  (`legacy` or `new`), `label`, and sampling `weight`. Its PRs and labels must
  be present in the verified holdout. It stays on the scan server.
- The pinned JSON plan has `snapshot_id`, `training_receipt_sha256`,
  `benchmark_id`, `benchmark_sha256`, `scoring_tier`, `scoring_session`,
  `training_cost_usd`, and `models`. Paid scoring also requires
  `prompts_sha256`. Each of the `incumbent` and `candidate`
  models has a `version` and a SHA-256 `artifact_sha256`.
- Each scoring directory contains `scores.jsonl` with `id` and log-odds
  `answer`, and a `receipt.json` with `model`, `benchmark_sha256`,
  `scores_sha256`, `scoring_tier`, `scoring_session`, ISO-8601
  `completed_at` with a timezone, and `cost_usd`. The evaluator rejects missing,
  duplicate, and non-finite scores so an incomplete comparison cannot advance
  the scheduler.

The receipt reports weighted top-decile capture and precision for repositories
with at least ten positive examples, the paired 95% capture-gain interval, and
weighted Brier score. It carries only aggregate metrics and provenance digests.
The scorer reserves the uncached prefill and one output token before each request
batch. The pinned Tinker client submits each paid request once and polls its
result separately. A durable ledger shares the approved cap across both models
and counts requests with uncertain outcomes. The scorer checks Tinker's published
rates before scoring and periodically during the run, and pauses if either rate
exceeds the ledger rates. The scheduler verifies the historical holdout
receipt against the pending snapshot before applying the two-flat-run rule.

A forward comparison uses `--forward` with a separately verified holdout snapshot.
Its plan pins that snapshot and both models' training completion times. The
benchmark must start after both models trained. The promotion decision additionally
requires passing calibration checks for the candidate's own threshold and an
owner approval tied to the exact evidence digests. The decision command records
eligibility for deployment. Deployment remains a separate operation.

MLflow can mirror aggregate metadata from the receipt independently of scoring,
scheduling, and serving. Private-contribution intake and live-outcome ingestion
are tracked separately in [HOK-3646](https://linear.app/hokusai/issue/HOK-3646)
and [HOK-3720](https://linear.app/hokusai/issue/HOK-3720).
