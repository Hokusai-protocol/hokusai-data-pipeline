# Rework Risk shadow pilot (HOK-2833)

A one-week pilot that scores open PRs through the live route, as a customer would. It
posts nothing to GitHub. It answers two questions:

- **Now:** does the live route work at volume? It measures latency, failures and
  declines (abstentions), flag rate, and how often the reader answers.
- **After 30 days:** do live scores on open PRs predict rework? The recorded rows are
  labelled later with `cr-0.2.0`.

HOK-2824 decided **go without flags**. Read `flagged` as data only, not as an advisory
result, until HOK-3659 recalibrates the threshold.

## What it scores

| Arm | Repos | Share of PRs | Provider budget |
| --- | --- | --- | --- |
| `hokusai` | `hokusai-sdk`, `hokusai-data-pipeline` | all | USD 10 |
| `holdout` | HOK-3612's held-out repos | a fixed 20%, by hash | USD 40 |

The pilot scores open PRs updated in the last 7 days. It skips drafts and bots. Each new
head is scored once, up to 3 heads per PR, and at most 60 requests run per pass. Our own
PRs often merge within minutes (the pipeline's median is 13 minutes), so the job runs
every 10 minutes. Even so, the `hokusai` arm leans toward longer-lived PRs.

Provider cost is not in the route's response. The budget therefore counts every accepted
request at USD 0.06, above the measured 0.053. The true cost is joined later from the
inference log ids. Each scored request also charges USD 0.10 to the pilot key's account.

## Privacy

- The config names the held-out repos, so it lives only in
  `s3://hokusai-pipeline-data-development/arbiter-shadow/hok-2833/`. It never goes to
  git.
- Rows record identity, timing and the result, never PR text.
- Logs print counts only. A failed run prints just the error type.

## Operate

```bash
# 1. Write the config (prints counts only).
python -m src.arbiter.rework_shadow init \
  --store s3://hokusai-pipeline-data-development/arbiter-shadow/hok-2833 \
  --holdout-view ~/hokusai-data/hok-3612-rollout-eligibility/snapshots/hok-3612-315f4f0c922f/holdout-evaluation-private-view.parquet \
  --start-at 2026-12-14T00:00:00Z --days 7

# 2. Set the API key secret, then enable the schedule
#    (hokusai-infrastructure: environments/rework-shadow-pilot.tf).

# 3. Read pooled numbers at any time.
python -m src.arbiter.rework_shadow report \
  --store s3://hokusai-pipeline-data-development/arbiter-shadow/hok-2833
```

To stop the pilot, disable the schedule, or let `end_at` pass. Keep the rows for the
30-day follow-up.
