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
inference log ids. Each scored request also charges USD 0.02 to the pilot key's account (HOK-3757; it was USD 0.10 before).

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

Pass `--from 2026-12-17T00:00:00Z --until 2026-12-18T00:00:00Z` to report on
requests made during that UTC day. The start is inclusive and the end is
exclusive. With both options omitted, the report covers all stored rows. The
report shows the requested bounds and the first and last matching request times.
A bounded report counts and excludes older rows that have no request timestamp.

Per arm, `requests` counts all attempts and `rejected_attempts` counts refusals
before admission. `eligible_attempts` counts requests admitted by the API.
`eligible_score_rate` divides successful scores by eligible attempts, including
those that subsequently abstained, failed, or timed out in the denominator.
`abstention_rate` and the existing blended `error_rate` both use all attempts.
For a service reliability readout, use `failure_breakdown` to distinguish
eligibility rejections from input validation, operational failures, and other
refusals. Each group gives attempts and distinct repo and PR counts. A missing
reason is reported as `unknown`. The breakdown uses the terminal HTTP status
when recorded and the initial status for older refusal rows.

In CloudWatch Logs Insights, select the API log group and the same time window.
The following query groups API rejection events by route, caller class, HTTP
status, and stable error code. Caller class identifies the route's auth type.

```text
fields @message
| filter @message like /rework_risk_rejection/
| parse @message /"caller_class": "(?<caller>[^"]+)"/
| parse @message /"error_code": "(?<reason>[^"]+)"/
| parse @message /"http_status": (?<status>\d+)/
| parse @message /"route_template": "(?<route>[^"]+)"/
| filter ispresent(reason)
| stats count(*) as requests by route, caller, status, reason
| sort requests desc
```

Each event also includes a UTC timestamp, method, and request ID. The route uses
placeholders for installation and score IDs. Framework validation failures use
`request_validation_failed` and install auth failures caused by an unset or blank
service token use `installation_auth_unconfigured`.

To stop the pilot, disable the schedule, or let `end_at` pass. Keep the rows for the
30-day follow-up.
