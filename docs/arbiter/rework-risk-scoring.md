# Fit and score Rework Risk 0.2.0

Fit with the assembled HOK-3028 development dataset, the SDK feature validator,
and the two development answer caches. The fit only reads cached answers.
Keep the fitted artifact locally and load it only from a trusted source. It
contains serialized scikit-learn objects and requires the fitting version of
scikit-learn.

```sh
python scripts/arbiter/rework_risk.py fit \
  --dataset ~/hokusai-data/arbiter-datasets/rr-time-2026-02-01-h30-cr020-v2 \
  --answers ~/.hokusai-private/hok-3027/dev-scores.jsonl \
  --answers ~/.hokusai-private/hok-3028-arm5-v2/llm-scores.jsonl \
  --out /path/to/local/rework-risk-0.2.0.joblib
```

The 90th percentile uses the frozen sample of positives and 2.5% of negatives,
with the existing population weights. Each sampled row is scored by a fit
that excludes its repository. The interval resamples repositories and keeps
their sampled scores and weights together. The published threshold is fixed
for all scored repositories.

```sh
python scripts/arbiter/rework_risk.py score \
  --repo OWNER/REPO --visibility public \
  --corpus /path/to/corpus --model /path/to/local/rework-risk-0.2.0.joblib \
  --from 2026-05-01 --until 2026-05-09 \
  --cache-dir /path/to/local/scoring-cache --cap-usd 40 \
  --out /path/to/local/scores.json
```

Supply visibility from the repository metadata. Private repositories need
`--visibility private --consent /path/to/consent.json` with the owner consent
record from HOK-3550. The required fields are `who`, `repo`, `when`
(an ISO 8601 timestamp with offset), and `disclosure_version`. Consent is
validated before preparing any request.

The scorer uses the merge-time features, git clone, and evidence under
`<corpus>/<owner>__<repo>/`. It scores all collected feature rows in the
half-open UTC window regardless of label maturity. Labels are only needed to
fit the model. Training repositories are refused.

The command reserves $0.0375 for each new batch reading. Budget about 2.3 times
the expected spend. The provider reports token usage after processing. The
scores header records actual cost collected in this invocation and the total
cached cost for the window. A run that leaves available readings unprocessed
writes a partial result and exits with code 2. Rerun with the same local cache
to collect pending batches and request the remaining readings. A complete
rerun with the same feature rows sends no requests. Keep the cache and corpus
local. For successful scores, rank 1 is the highest probability and ties are
ordered by ascending PR number. The flag compares the score to the fitted
threshold independently of its rank.

## Environment for paid scoring

The scorer needs the model's fitting environment and the provider client:

```sh
pip install -r requirements.txt -r requirements-arbiter.txt
```

- The fitted model loads only with the scikit-learn version it was fitted
  with (1.4.0). Another version fails while unpickling.
- A virtualenv built from `requirements.txt` alone can fit and can rescore
  from a cache at a $0 cap, but has no `anthropic` package and cannot buy
  readings.
- When a provider request fails, the error names the provider's status and
  message (an invalid key, an empty balance). Readings already paid for stay
  in the cache.

## Provenance a report needs

Scores are `rework_risk_scores/1.1.0`. The header names the exact model file
(`model_file_sha256`) and the number of training repositories. Models fitted
as `rework_risk_model/1.1.0` also record the latest training merge
(`training_rows_merged_before`) and when the training dataset was assembled
(`training_dataset_created_at`). A 1.0.0 model still scores, but its scores
lack those two dates and the SDK report scan refuses them. Each row carries
`as_of`, the merge time its features were built for. Fit again to get
them: the fit reads cached answers only and the threshold does not change.
