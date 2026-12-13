# Hosted Arbiter report store

The pipeline serves the site's existing `POST /api/v1/arbiter/reports` lookup
with a JSON body containing `org` and `repo`. The same path accepts `PUT` with
the complete report JSON for ingestion and returns HTTP 204 after storage.
Lookups return the original report bytes as JSON.

The write path uses the SDK's closed v1 and v2 JSON Schemas, vendored from
SDK commit `76a5b675a3d256fc29e26fcd013e63bd729f6018` (#170). In v2,
`retrospective.scored_not_reported` must be present and can be null.
Regenerate pre-#170 artifacts with the SDK report scanner and cached
`--retrospective-scores` using the original repository, window, and clock.
Check the regenerated payload with the SDK's `validateArbiterReportV2`
before staging so the SDK's cross-field invariants are also checked.

## Public PR browser

The site calls `POST /api/v1/arbiter/reports/prs` with its existing upstream token
after checking that the report row is public. Send `org`, `repo`, and a `query`
object containing the same filters and page as the site URL. The response is
one page of up to 20 rows, counts for each view, and merge months for filters.
The report store builds a versioned compact index in the private S3 bucket on
upload. Older reports build the same index on first use, with no file moves or
bulk re-ingestion. Each index is tied to its report revision.

The API looks up public GitHub titles on cache misses. Set the optional
`GITHUB_PUBLIC_METADATA_TOKEN` on the ECS API task to use one GraphQL request
per page. The API verifies repository visibility in the GraphQL response.
Without a token, it uses anonymous public REST requests and returns the PR
rows even when GitHub withholds titles or rate-limits the lookup.

Roll out the pipeline first. Confirm a service-authenticated lookup for an
existing v1 and v2 report produces the expected page and a lookup without the
service token returns 401. After the site rollout, compare the public PR
browser with the API page for a filtered second page. Check that a private
report still returns 404 to anonymous viewers and that owners can still see
the correction controls.

## Staging configuration and round trip

- Set `ARBITER_UPSTREAM_TOKEN` to the same server-side secret in the site and
  pipeline. Give the ingester its own distinct `ARBITER_INGEST_TOKEN`, stored
  in the pipeline and the ingest runner. Lookup accepts the site's service
  token and ingest accepts the ingest token.
- The pipeline uses `ARBITER_REPORTS_BUCKET` when set and otherwise uses
  `HOKUSAI_CONTRIBUTIONS_BUCKET`. Use the staging bucket with its existing S3
  encryption and public access block. The task role needs object read/write
  for `arbiter/reports/*`, permission to distinguish missing keys via
  `s3:ListBucket`, and the bucket's required KMS permissions.
- Set the site's `API_SERVICE_URL` to the staging pipeline and leave
  `ARBITER_REPORTS_PATH` unset for the default route. Confirm that the site
  row for the staged repository is `PRIVATE` before ingest. If the repo
  already has a public report in staging, use an isolated staging site
  database or another private staging repo. The site owns visibility and
  reviewer access.
- Upload the regenerated real report with a service-authenticated
  `PUT /api/v1/arbiter/reports` and verify HTTP 204. Use the site's lookup
  token with `POST` and compare the HTTP 200 response bytes with the input.
- After HOK-2828 is deployed, request
  `GET /api/arbiter/reports/<org>/<repo>?preview=1` in the staging site using
  an authorized reviewer session. Verify HTTP 200 and
  `schema_version: arbiter_report/v2`. Make the same request without a
  session or preview token and verify HTTP 404. Use the same proxy with an
  existing v1 report and verify HTTP 200 and `schema_version: arbiter_report/v1`.

## Verification for HOK-3606

- SDK `pnpm check:arbiter-report` passed. The SDK v2 validator accepted the
  pinned retrospective fixture and the regenerated public `cli/cli`
  report from the cached HOK-3552 scores. The report accounts for 2,000
  scored PRs, with 1,950 reported and 50 accounted for separately.
- All nine pipeline tests passed against its FastAPI app with an in-memory
  S3 substitute. The v1 and v2 fixtures and the regenerated `cli/cli` report
  returned byte-for-byte. Set `ARBITER_REAL_REPORT` to the regenerated
  artifact when running `pytest tests/api/routes/test_arbiter_reports.py`
  to include that report in the test.
- The site's 16 proxy unit tests passed, including authorized HTTP 200
  and denied HTTP 404 behavior with mocked access and upstream calls.
  On the HOK-2828 working tree, the contract suite passed its functional
  cases and failed the 2-second performance check for a 20,000-PR report.
- The deployed pipeline task definition had no Arbiter environment settings.
  The default API path returned HTTP 401 anonymously and HTTP 503 from the
  generic usage debit middleware with a pipeline API key. The linked Vercel
  preview had no Arbiter route override or lookup token, and an anonymous
  request to the preview URL returned a redirect before a report could be
  verified. The staged v2 reviewer and anonymous responses and existing v1
  proxy response are pending the pipeline configuration and HOK-2828
  deployment.

## Withdraw a staged v2 report

Each version has its own S3 object, using a lowercase repository slug.
`POST` prefers `arbiter/reports/v2/<org>/<repo>.json` and falls back to
`arbiter/reports/v1/<org>/<repo>.json` when the v2 key is absent.

Keep the staging row private. With the staging storage operator role,
remove the specific v2 object at `arbiter/reports/v2/<org>/<repo>.json`.
On a versioned bucket, a normal S3 delete creates a delete marker for the
current key. Call the site's existing
`POST /api/webhooks/arbiter-report-updated` with the webhook's service token
and the same `org` and `repo` to invalidate that repo's cached payload.
Verify that the upstream and the authorized site proxy serve v1 for a repo
with a v1 object, or return 404 for a repo with no remaining report. Verify
another v1 repo through the proxy as a control.
