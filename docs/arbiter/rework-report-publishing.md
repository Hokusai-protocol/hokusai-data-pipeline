# Publish the expanded Rework Risk report cohort

[HOK-3751](https://linear.app/hokusai/issue/HOK-3751) publishes descriptive reports from the
completed April–July scans. The other 200 reports already use the same observation window.
The SDK reads the saved corpus locally and emits validated text-free v2 reports. It does not
call GitHub or a model. The hosted reports include no training or holdout assignment.

## Scan-server staging

Use the existing scan user and installed SDK. The default invocation enumerates only
input file names and prints counts. Bulk generation requires the first comparison
receipt, since report generation shares the server and disk with that evaluation.
Use a private work directory with room for the reports.

```sh
snapshot=/data/rework-training/snapshots/hok-3725-a151c0a55200708af137
python3 scripts/arbiter/rework_stage_reports.py --snapshot "$snapshot"

# Set staging_bucket to the infrastructure output rework_report_staging_bucket.
# Run after the comparison receipt exists. Keep --limit 8 for the canary, then
# repeat without it for the complete batch.
nice -n 10 ionice -c 2 -n 7 python3 scripts/arbiter/rework_stage_reports.py \
  --snapshot "$snapshot" --sdk-cli /opt/hokusai-sdk/packages/scan/dist/cli.js \
  --work-dir /data/scan/report-staging --bucket "$staging_bucket" \
  --comparison-result /data/rework-training/runs/first-/comparison/result.json \
  --limit 8 --publish
```

For a deferred canary, install the matching `deploy/rework-report-canary.*` units
and the staging script at `/data/scan/report-publishing/rework_stage_reports.py`.
Set `REWORK_REPORT_SNAPSHOT` and `REWORK_REPORT_STAGING_BUCKET` in
`/etc/default/rework-report-canary`. Enable the timer. The service waits for the
comparison receipt and idle training services, then stages eight reports once.

The runner uses one SDK build at a time and resumes from matching report receipts.
It skips reports under 300 PRs and those over the hosted 40 MiB limit. It uploads
a private manifest last with report hashes and any skipped repos. The scan role
can write objects under `reports/` and does not hold site credentials.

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
