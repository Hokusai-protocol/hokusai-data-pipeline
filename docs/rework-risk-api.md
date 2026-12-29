# Rework Risk API: score one open public PR

Rework Risk estimates the chance that a pull request needs **corrective rework
within 30 days of merging**. The model is `rework-risk/0.3.0`, our own fine-tuned model, trained on the
outcomes of merged pull requests in public repositories. You can score any open PR in a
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
        "options": {"model_version": "rework-risk/0.3.0"}
      }'
```

| Input | Required | Meaning |
|---|---|---|
| `repo` | yes | `owner/name` of a public GitHub repository |
| `pr_number` | yes | An open pull request in that repository |
| `expected_head_sha` | no | The head commit you mean to score. If the PR has moved on, the request is refused instead of scoring a different revision. |
| `options.model_version` | no | Pins the model. Only the current version is served; any other version is refused. |

### While the score is being computed: `202 Accepted`

A score usually takes a few seconds once the repository is cached. The first request
for a revision returns right away:

```json
{
  "model_id": "rework-risk",
  "inference_log_id": "9b6c3f0e-5d0a-4f43-9a0c-6f6d1a2b7c11",
  "status": "pending",
  "repo": "pallets/click",
  "pr_number": 3880,
  "head_sha": "d2a4dc2c838c668fb9668fba87f65d543648d15a",
  "model_version": "rework-risk/0.3.0",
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
  "model_version": "rework-risk/0.3.0",
  "result": {
    "score_status": "scored",
    "probability": 0.0313,
    "risk_band": "below_top_decile",
    "flagged": null,
    "threshold": 0.0416,
    "outcome": "corrective_rework",
    "horizon_days": 30,
    "head_sha": "d2a4dc2c838c668fb9668fba87f65d543648d15a",
    "base_sha": "bb695aaecdef95832d167fc1d508921745aa824e",
    "as_of": "2026-12-11T13:57:48.587Z",
    "diff_truncated": false,
    "abstention_reason": null
  }
}
```

- `probability` is the 30-day corrective rework risk for the scored head (`head_sha`).
- `risk_band` is `top_decile` when `probability` is at or above `threshold`, and `below_top_decile`
  otherwise. The threshold was set so that about 10% of PRs in the training repositories reach it. The
  share in your repository can be higher or lower.
- `flagged` is always `null` in this version. Advisory flags stay off until the model is tested on PRs
  merged after its base model's release (late January 2027).
- `diff_truncated` is true when the change was too long to read whole.
- `as_of` is when the head was first resolved. The title and description are read as of then.
- `score_status` is `abstained` (with `abstention_reason`, `probability: null`) when the model cannot
  score the change, for example `empty_diff`. You are not charged for an abstention.

The model was measured on 19 public repositories it was not trained on, with each PR as it stood just
before merging. About 3% of those PRs were reworked. The PRs are older than the base model's release, so
it may have seen some outcomes. Scores on drafts and early commits have not been measured.

## Errors

Errors are JSON: `{"error": "<code>", "message": "...", ...}`. You are not charged for any of them.

| Status | `error` | What to do |
|---|---|---|
| 401 | (auth) | Missing or invalid API key. |
| 402 | `insufficient_funds` | Top up the balance on your account or organization. |
| 403 | `private_repository` | API keys score public repositories only. |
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
retried, for example the model timing out. Send the `POST` again to retry. Retries are deduplicated:
an attempt that worked is never run again, and you are never charged twice for the same head.

## Retries, timeouts and limits

- **Idempotent by revision.** Every request for the same `repo`, `pr_number`, head and model version
  shares one score. Retrying is always safe.
- **Client retries.** On `503`/`504`, retry after `Retry-After`, with exponential backoff (cap 60s). On
  `202`, poll; don't `POST` again unless the poll shows `last_error`.
- **Server timeouts.** GitHub reads time out at 15s, clone fetches at 120s (300s for a first clone), the
  model at 180s, and a whole score at 900s.
- **Latency.** The model answered 40 test PRs in 3.5s at p50 and 8.8s at p95 (17 December 2026, measured
  outside AWS). Fetching from GitHub adds to that. A repository's first score also clones its history,
  which can take a few minutes for large repositories.

## Privacy

The API reads the PR's title, description, commits and diff from GitHub. It sends the title,
description and diff to Tinker (Thinking Machines), which runs our model. Before that it removes
links, issue numbers and the repository's full name from all of the text, and email addresses, user
names and the project's name from the title and description. For private repos it also replaces
obvious secrets with `[secret]`: tokens with a known prefix, private key blocks, passwords in
connection strings, and literal values given to names like `api_key`. It can't find every secret. It
stores and logs only identifiers (`repo`, `pr_number`, head SHA), the score and its
metadata, never PR text. The one exception is a repo whose admin agreed to training: see
[training grants](arbiter/rework-training-grants.md), which are switched off. The same holds for private repos scored through the GitHub App (below):
their clone exists only while the score runs, and a crash is logged by its error type only.

## GitHub installations (internal)

The website scores PRs for GitHub App installations through these routes. They take
`REWORK_RISK_SERVICE_TOKEN`, never a customer API key, and answer 503 until it is set.

| Request | Effect |
|---|---|
| `PUT /api/v1/models/rework-risk/installations/{id}` | Enrols the installation in sponsored scoring. Optional body: `{"account_login": "acme"}`. Safe to repeat. |
| `DELETE /api/v1/models/rework-risk/installations/{id}` | Withdraws it after an uninstall. Only an auth admin can undo this, so don't use it to pause. |
| `POST /api/v1/models/rework-risk/installations/{id}/scores` | Same body, answers and errors as `/predict`. |
| `GET /api/v1/models/rework-risk/installations/{id}/scores/{inference_log_id}` | Polls a request made for that installation. |
| `POST /api/v1/models/rework-risk/installations/{id}/consents` | Records an admin's consent to scoring one private repo. Works with scoring off. |
| `DELETE /api/v1/models/rework-risk/installations/{id}/consents/{consent_id}` | Withdraws it. Safe to repeat. Works with scoring off. |
| `POST /api/v1/models/rework-risk/installations/{id}/training-grants` | Records an admin's agreement to train on one repo's PRs (HOK-3646). `503 training_unavailable` while training is off. |
| `DELETE /api/v1/models/rework-risk/installations/{id}/training-grants/{grant_id}` | Ends it and deletes the PRs no training run has used. Safe to repeat. Works with training and scoring off. |

### Reading GitHub

An installation's request reads GitHub with a short-lived token for that installation, limited to
the one repo. GitHub refuses the token when the repo is not in the installation, so one installation
never reads another's repo. API keys read public repos with the shared token, as before.

If the token can't be had for a reason that says nothing about the repo (the App's id or key is
not set, GitHub refused the key, or GitHub is down), a request without consent falls back to the
shared token, which reads public repos only. So public scoring keeps working before the App is set
up. A request with consent never falls back: it gets the error (`503 github_app_unconfigured`, ...).
`repository_not_accessible` never falls back: the installation does not have the repo.

### Private repos (HOK-3734)

A private repo is scored only for an installation, and only with a consent record kept here.

1. When an admin agrees to the disclosure, the website records it:

   ```json
   POST /installations/{id}/consents
   {"repo": "acme/app", "disclosure_version": "2026-12-18", "consented_by": "<GitHub login>",
    "consented_at": "2026-12-18T10:00:00Z"}
   ```

   It answers `201` with `consent_id`. Only the current disclosure version is accepted (`409
   disclosure_outdated` otherwise, with the current `disclosure_version`). `consented_at` is optional
   and needs a time zone. The website checks that the person administers the repo before this.
2. Each score request for that repo names the record and the version the admin saw:

   ```json
   POST /installations/{id}/scores
   {"inputs": {"repo": "acme/app", "pr_number": 12},
    "consent": {"id": "<consent_id>", "disclosure_version": "2026-12-18"}}
   ```

   The API checks, before asking GitHub for anything (not even a token), that the record exists for
   this installation, names this repo, is for the current disclosure, matches the version sent, and
   has not been withdrawn. Otherwise it answers `403 consent_required`. The worker checks again
   before it reads the PR, so a withdrawal stops a score that is still queued.
3. Send `consent` for every private repo. A request without it for a repo that turns out to be
   private is refused with `consent_required` (`reason: missing`) after reading only the repo's
   visibility, never PR text.

The current disclosure version is `CURRENT_DISCLOSURE_VERSION` in `src/arbiter/rework_consent.py`.
It must equal `DISCLOSURE_VERSION` in the website's `lib/rework-check/disclosure.ts`; bump both
together, and existing consents stop allowing scores until the admin agrees again.

The result is the same shared score the API returns for that head. The auth service decides who
pays. Besides the errors above, expect:

| Status | `error` | Meaning |
|---|---|---|
| 402 | `promotional_budget_exhausted` | The sponsored budget is spent. |
| 404 | `installation_not_linked` | Enrol the installation first. |
| 409 | `installation_inactive` | It was withdrawn. An admin must restore it. |
| 409 | `sponsored_usage_disabled` | Sponsored scoring is turned off. |
| 429 | `usage_cap_reached`, `provider_spend_cap_reached` | A usage cap is full. When the auth service says which, `scope` (for example `pull_request` or `repo`), `period` and `limit_count` name it. `held_for_first_scores: true` means the repo is only near its daily limit: the rest is kept for PRs without a score, and this PR already has one. |
| 403 | `consent_required` | A private repo without a consent that holds. `reason` is `missing`, `unknown`, `withdrawn`, `repo_mismatch`, `disclosure_outdated` or `disclosure_mismatch`; `disclosure_version` is the current one. Also a poll's `error` if the consent was withdrawn while queued. |
| 404 | `repository_not_accessible` | The installation does not have this repo (or the App lacks a permission). |
| 403 | `training_grant_required` | The repo's scores are free in exchange for training, and no training grant is in force. |
| 404 | `consent_not_found` | Withdrawing a consent this installation does not have. |
| 503 | `github_app_unconfigured`, `github_app_rejected` | The App's id or key is not set, or GitHub refused it. |

## Operations

- **Choosing the model.** `REWORK_RISK_MODEL_S3_URI` and `REWORK_RISK_MODEL_SHA256` name one file in
  the private models bucket, and that file decides the model:
  - `rework-risk-0.3.0.json`: the fine-tuned model. It holds the version, the three samplers on Tinker
    and the threshold together, because the threshold is right only for those three.
  - `rework-risk-0.2.0-m1.1.0.joblib`: the previous model, which reads PRs through a frontier model.
- **Rollback to 0.2.0.** Point those two settings back at the `.joblib` file and redeploy. No code changes.
  Scores queued under the other version are released uncharged, and the caller is told to ask again.
- **Turning scoring off.** Set `REWORK_RISK_ENABLED=false` on the API service. The route then answers like
  an unknown model. Stored scores and requests are kept, so usage can still be reconciled.
- **Alarm.** The log word `REWORK_RISK_ALERT` raises a CloudWatch alarm. What follows it says why:

  | Word | Meaning | What to do |
  |---|---|---|
  | `tinker_billing` | Tinker answered 402. Scores fail, uncharged. | Top up the Tinker account. |
  | `tinker_auth` | Tinker refused the key. | Check the key's secret, then redeploy. |
  | `tinker_client` | The client broke: a missing package or a wrong sampler. | Roll back, then fix the image. |
  | `model_unavailable` | The manifest or tokenizer did not load. | Check the two settings, or roll back. |
  | `score_change` | Tinker's scores moved on the daily watch. | Check the threshold still holds before trusting the band. |
  | `prompt_change` | A watched PR's text no longer gives the same prompt. | Check for a code change first, then for an edited PR. |
  | `watch_incomplete`, `watch_failed`, `watch_set` | The daily watch could not do its job. | Read the log lines around it. |
- **The daily watch.** Ten merged public PRs are scored 10 minutes after the API starts and every 24 hours
  after that, for about 4 cents a run. `REWORK_RISK_WATCH_HOURS=0` turns it off.
- **Configuration.**
  - `REWORK_RISK_GITHUB_TOKEN`: a read-only token for public data, used for API keys.
  - `REWORK_RISK_GITHUB_APP_ID`, `REWORK_RISK_GITHUB_APP_PRIVATE_KEY`: the GitHub App, for
    installation requests. Unset (or `unset`), installations score public repos with the shared
    token, and private repos answer `github_app_unconfigured`.
    Private repos need the App's **Repository contents: read** permission, to clone them.
  - `TINKER_API_KEY`: the fine-tuned model.
  - `ANTHROPIC_API_KEY`: only for a rollback to 0.2.0.
  - `REWORK_RISK_SERVICE_TOKEN` (optional): the website's token for the installation routes.
  - `REWORK_RISK_CLONE_ROOT` (optional): the clone cache.
- **Billing profile.** The auth service must have a `rework-risk` pricing row before the route is
  enabled (`POST /api/v1/admin/model-pricing`), with:
  - `cost_per_request=0.02`: the listed price per scored PR. It must equal the auth service's
    `INSTALLATION_SCORE_PRICE_USD`, the price users agree to. Leave `reserve_amount` unset.
  - `billing_unit=scored_subject`
  - `charge_mode=reserve_then_commit`
  - `dedup_scope=subject`

  Without that row, the generic predict debit would also charge each request.
