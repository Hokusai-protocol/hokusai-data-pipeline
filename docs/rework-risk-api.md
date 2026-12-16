# Rework Risk API: score one open public PR

Rework Risk estimates the chance that a pull request needs **corrective rework
within 30 days of merging**. The model is `rework-risk/0.2.0`. You can score any open PR in a
**public** GitHub repository with a standard Hokusai API key. You don't need to install the GitHub App.

The GitHub Check uses the same scoring path, so the App and the API return the same result for
the same head commit and model version.

## Setup

1. Create an API key in the Hokusai dashboard (keys start with `hk_live_`), or use one you already have.
2. Make sure the key's account or organization has a balance. Each scored head commit costs one Rework
   Risk unit. You pay once per head commit: asking again for the same head, or retrying, is free.
3. Export the key: `export HOKUSAI_API_KEY=hk_live_...`

## Score a PR

```bash
curl -sS -X POST https://api.hokus.ai/api/v1/models/rework-risk/predict \
  -H "Authorization: Bearer $HOKUSAI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
        "inputs": {
          "repo": "pallets/click",
          "pr_number": 3880,
          "expected_head_sha": "d2a4dc2c838c668fb9668fba87f65d543648d15a"
        },
        "options": {"model_version": "rework-risk/0.2.0"}
      }'
```

| Input | Required | Meaning |
|---|---|---|
| `repo` | yes | `owner/name` of a public GitHub repository |
| `pr_number` | yes | An open pull request in that repository |
| `expected_head_sha` | no | The head commit you mean to score. If the PR has moved on, the request is refused instead of scoring a different revision. |
| `options.model_version` | no | Pins the model. Only the current version is served; any other version is refused. |

### While the score is being computed: `202 Accepted`

A score usually takes 10–60 seconds, mostly for the model's reading of the diff. The first request
for a revision returns right away:

```json
{
  "model_id": "rework-risk",
  "inference_log_id": "9b6c3f0e-5d0a-4f43-9a0c-6f6d1a2b7c11",
  "status": "pending",
  "repo": "pallets/click",
  "pr_number": 3880,
  "head_sha": "d2a4dc2c838c668fb9668fba87f65d543648d15a",
  "model_version": "rework-risk/0.2.0",
  "poll_url": "/api/v1/models/rework-risk/scores/9b6c3f0e-5d0a-4f43-9a0c-6f6d1a2b7c11",
  "retry_after_seconds": 5
}
```

Poll `poll_url` with the same key, waiting `Retry-After` seconds between polls:

```bash
curl -sS https://api.hokus.ai/api/v1/models/rework-risk/scores/9b6c3f0e-5d0a-4f43-9a0c-6f6d1a2b7c11 \
  -H "Authorization: Bearer $HOKUSAI_API_KEY"
```

### When the score is ready: `200 OK`

```json
{
  "model_id": "rework-risk",
  "inference_log_id": "9b6c3f0e-5d0a-4f43-9a0c-6f6d1a2b7c11",
  "status": "scored",
  "head_sha": "d2a4dc2c838c668fb9668fba87f65d543648d15a",
  "model_version": "rework-risk/0.2.0",
  "result": {
    "score_status": "scored",
    "probability": 0.0313,
    "risk_band": "below_top_decile",
    "flagged": false,
    "threshold": 0.0508,
    "outcome": "corrective_rework",
    "horizon_days": 30,
    "head_sha": "d2a4dc2c838c668fb9668fba87f65d543648d15a",
    "base_sha": "bb695aaecdef95832d167fc1d508921745aa824e",
    "as_of": "2026-12-11T13:57:48.587Z",
    "reader_answer_obtained": true,
    "abstention_reason": null
  }
}
```

- `probability` is the 30-day corrective rework risk for the scored head (`head_sha`).
- `flagged` / `risk_band` compare it with a threshold fixed on training data: the top 10% of
  development PRs score at or above `threshold`.
- `as_of` is when the head was first resolved. Reviews, labels and the PR's age are read as of then.
- `score_status` is `abstained` (with `abstention_reason`, `probability: null`) when the model cannot
  score the change, for example `empty_diff`. You are not charged for an abstention.

Scores are calibrated on merged PRs. Live calibration on open PRs is tracked in HOK-2824. Until that
lands, treat scores on open PRs as rankings, not exact probabilities.

## Errors

Errors are JSON: `{"error": "<code>", "message": "...", ...}`. You are not charged for any of them.

| Status | `error` | What to do |
|---|---|---|
| 401 | (auth) | Missing or invalid API key. |
| 402 | `insufficient_funds` | Top up the balance on your account or organization. |
| 403 | `private_repository` | Private repositories are not supported in this release. |
| 404 | `not_found` | Check `repo` and `pr_number`. |
| 404 | `score_not_found` | The `inference_log_id` belongs to another key, or does not exist. |
| 409 | `head_sha_mismatch` | The PR moved past `expected_head_sha`. The response holds `current_head_sha`. |
| 409 | `model_version_unavailable` | Remove the pin, or pin the `model_version` given in the response. |
| 422 | `unsupported_input` | Only `repo`, `pr_number` and `expected_head_sha` are accepted. |
| 422 | `pr_not_open` | Only open PRs are scored. |
| 422 | `repository_too_large` | The repository is too large for live scoring. |
| 502 | `head_moved`, `diff_unavailable`, ... | This revision cannot be scored. Push again, or contact us. |
| 503 / 504 | `github_unavailable`, `github_timeout`, `github_rate_limited`, `model_unavailable` | Retry after `Retry-After` seconds. |

A poll that returns `202` with `last_error` means the last attempt failed in a way that can be
retried, for example the reader timing out. Send the `POST` again to retry. Retries are deduplicated:
they never buy a second reading, and you are never charged twice for the same head.

## Retries, timeouts and limits

- **Idempotent by revision.** Every request for the same `repo`, `pr_number`, head and model version
  shares one score. Retrying is always safe.
- **Client retries.** On `503`/`504`, retry after `Retry-After`, with exponential backoff (cap 60s). On
  `202`, poll; don't `POST` again unless the poll shows `last_error`.
- **Server timeouts.** GitHub reads time out at 15s, clone fetches at 120s (300s for a first clone), the
  reader at 240s, and a whole score at 900s.
- **Latency target.** p50 under 30s and p95 under 90s on a warm repository, to be confirmed by the
  staging measurements recorded in HOK-3643. A repository's first score also clones its history, which
  can take a few minutes for large repositories.

## Privacy

The API reads the PR's title, description, commits and diff from GitHub to compute the score. It
stores and logs only identifiers (`repo`, `pr_number`, head SHA), the score and its metadata, never PR
text.

## GitHub installations (internal)

The website scores PRs for GitHub App installations through these routes. They take
`REWORK_RISK_SERVICE_TOKEN`, never a customer API key, and answer 503 until it is set.

| Request | Effect |
|---|---|
| `PUT /api/v1/models/rework-risk/installations/{id}` | Enrols the installation in sponsored scoring. Optional body: `{"account_login": "acme"}`. Safe to repeat. |
| `DELETE /api/v1/models/rework-risk/installations/{id}` | Withdraws it after an uninstall. Only an auth admin can undo this, so don't use it to pause. |
| `POST /api/v1/models/rework-risk/installations/{id}/scores` | Same body, answers and errors as `/predict`. |
| `GET /api/v1/models/rework-risk/installations/{id}/scores/{inference_log_id}` | Polls a request made for that installation. |

The result is the same shared score the API returns for that head. The auth service decides who
pays. Besides the errors above, expect:

| Status | `error` | Meaning |
|---|---|---|
| 402 | `promotional_budget_exhausted` | The sponsored budget is spent. |
| 404 | `installation_not_linked` | Enrol the installation first. |
| 409 | `installation_inactive` | It was withdrawn. An admin must restore it. |
| 409 | `sponsored_usage_disabled` | Sponsored scoring is turned off. |
| 429 | `usage_cap_reached`, `provider_spend_cap_reached` | A usage cap is full. |

## Operations

- **Rollback.** Set `REWORK_RISK_ENABLED=false` on the API service. The route then answers like an
  unknown model. Stored scores and requests are kept, so usage can still be reconciled.
- **Configuration.**
  - `REWORK_RISK_GITHUB_TOKEN`: a read-only token for public data.
  - `ANTHROPIC_API_KEY`: the reader.
  - `REWORK_RISK_MODEL_S3_URI` and `REWORK_RISK_MODEL_SHA256`: the fitted model artifact.
  - `REWORK_RISK_SERVICE_TOKEN` (optional): the website's token for the installation routes.
  - `REWORK_RISK_CLONE_ROOT` (optional): the clone cache.
- **Billing profile.** The auth service must have a `rework-risk` pricing row before the route is
  enabled (`POST /api/v1/admin/model-pricing`), with:
  - `billing_unit=scored_subject`
  - `charge_mode=reserve_then_commit`
  - `dedup_scope=subject`

  Without that row, the generic predict debit would also charge each request.
