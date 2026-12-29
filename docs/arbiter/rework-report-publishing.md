# Publish the expanded Rework Risk report cohort

[HOK-3751](https://linear.app/hokusai/issue/HOK-3751) publishes descriptive reports from the
completed April–July scans. The other 200 reports already use the same observation window.
The SDK reads the saved corpus locally and emits validated text-free v2 reports. It does not
call GitHub or a model. The hosted reports include no training or holdout assignment.

## Scan-server staging

Run as the `scan` user. Without `--publish`, the script checks the inputs and prints counts.

Agent names depend on the SDK's attribution rule. The scan service stays on its own pinned SDK,
because changing that pin replaces the server. Install the SDK that builds reports beside it, in
its own folder, and name the rule it must use. The script refuses an SDK with another rule or
with local edits.

```sh
sdk=/data/scan/report-sdk
commit=c7f2a37665173b25bc729a5882a56f43b8070a8f   # attribution protocol 2.0.0 (HOK-3784)
git init -q "$sdk" && cd "$sdk"
git fetch -q --depth 1 https://github.com/Hokusai-protocol/hokusai-sdk "$commit"
git checkout -qf "$commit"
pnpm install --frozen-lockfile --silent
pnpm --filter @hokusai/core build && pnpm --filter @hokusai/scan build

# staging_bucket is the infrastructure output rework_report_staging_bucket.
# Keep --limit 8 for the canary, then repeat without it for the complete batch.
snapshot=/data/rework-training/snapshots/hok-3725-a151c0a55200708af137
nice -n 10 python3 rework_stage_reports.py --snapshot "$snapshot" --sdk-dir "$sdk" \
  --attribution-version 2.0.0 --work-dir /data/scan/report-staging \
  --bucket "$staging_bucket" --jobs 3 --limit 8 --publish
```

The script compares the new scans' rework evidence with the published repos, prints both rates,
and stops if the new scans found no fixes through issues. Read both rates before publishing. The
scan server's GitHub token must be a classic token with no scopes: the first scans used a
fine-grained token, and GitHub returned no issue or PR mentions for it, without an error.

To rebuild after only the outcomes changed, pass `--reuse-features <earlier reports folder>`.
It skips the slow diff features and gives the same report.

Building doesn't wait for retraining. Training runs on Tinker, and the server is nearly idle.

A rerun continues where the last one stopped. Reports are kept in a folder named for the SDK
commit, so a new SDK rebuilds all of them. The script skips reports under 300 PRs and those over
the hosted 40 MiB limit. It uploads a private manifest last, with report hashes, the SDK commit
and any skipped repos. A failed build leaves an `.error.log` next to the reports. The scan role
can only write objects under `reports/`, and holds no site credentials.

## Off-server ingestion

Use the printed manifest key and an AWS identity with read access to the staging
bucket. Supply the production ingest and webhook tokens through the ingest runner's
secret environment. Use a persistent ledger for the canary and full batch.

```sh
python3 scripts/arbiter/rework_fetch_reports.py --bucket "$staging_bucket" \
  --manifest "$manifest_key" --out "$batch_dir"

node "$site/packages/web/scripts/ingest-arbiter-reports.mjs" \
  --dir "$batch_dir" --repos "$batch_dir/repos.txt" --ledger "$ledger" \
  --repo-visibility public --dry-run

node "$site/packages/web/scripts/ingest-arbiter-reports.mjs" \
  --dir "$batch_dir" --repos "$batch_dir/repos.txt" --ledger "$ledger" \
  --repo-visibility public

node "$site/packages/web/scripts/ingest-arbiter-reports.mjs" --webhook-only \
  --repos "$batch_dir/repos.txt" --ledger "$ledger" --repo-visibility public
```

Use a temporary ledger for dry runs if the production ledger already contains
successful uploads. Check that every batch repo has a PUBLIC report row and a
successful metrics save in the webhook ledger. A 200 alone does not verify the
metrics. Reconcile failed or skipped entries and check the signed-out report
pages and the live AI Coding Index's All repos view before expanding the canary.
