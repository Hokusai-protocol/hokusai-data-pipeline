# Cheaper readers for Rework Risk v2 (HOK-3028)

A product-cost experiment. `rework-risk/0.2.0` reads each PR with a frontier
model (`claude-opus-5-5`). This asks whether a cheaper model could do the
reading. It is not a gate arm: nothing is registered, and no frozen file is
changed.

## Verdicts

The decision rule was fixed before any answer was read. A cheaper reader is
"adoptable" if its stacked macro top-decile capture on all held-out rows is
within 3 points of the frontier reader's and the lower bound of the paired 95%
interval (cheaper minus frontier) is above −8 points.

| Reader | Stacked capture | Frontier reader | Difference (95% interval) | Verdict |
| --- | --- | --- | --- | --- |
| `claude-haiku-5-5` | 25.5% | 39.4% | −13.9 pp (−20.3 to −3.5) | **Not adoptable** |
| Kimi K3.1 Pro | not evaluated | | | **No verdict**: stopped at the spend cap after a 100-row pilot |

Haiku fails both parts of the rule. It is lower than the frontier reader in 11
of 12 repos.

## Haiku 5.5

Model `claude-haiku-5-5`, Anthropic API, effort `medium`, the frontier arm's
instructions and answer schema unchanged. Knowledge cutoff June 2026, the same
as the frontier reader's, so "after cutoff" is the same split: merges after
2026-06-30.

Held-out rows are the 3,844 the frontier reader answered (1,728 positives, 12
repos). After the cutoff: 579 rows, 263 positives, 6 repos with enough
positives. Chance for capture is 10%.

| Macro top-decile capture | Haiku | Frontier | Haiku minus frontier |
| --- | --- | --- | --- |
| Stacked, all rows | 25.5% | 39.4% | −13.9 pp (−20.3 to −3.5) |
| Stated probability, all rows | 27.6% | 37.4% | −9.8 pp (−17.1 to −1.4) |
| Stacked, after cutoff | 33.5% | 45.3% | −11.8 pp (−24.4 to +1.0) |
| Stated probability, after cutoff | 33.7% | 47.0% | −13.3 pp (−25.4 to −1.7) |

| Calibration, all rows | Haiku | Frontier | Haiku minus frontier |
| --- | --- | --- | --- |
| Brier, stacked | 0.0165 | 0.0160 | +0.0004 (+0.0002 to +0.0007) |
| ECE, stacked | 0.0145 | 0.0096 | +0.0050 (+0.0019 to +0.0071) |
| Mean stated probability (true rate 2.0%) | 8.8% | 10.1% | |

- **Ranking.** Haiku's reading is much weaker. Its stacked capture of 25.5% is
  close to the arms that read no text on the same rows: 20.2% for arm 2
  `jit_gbm` and 23.5% for `rework-risk/0.1.0`
  (`hok-3028-arm-5-v2.md`).
- **Stacking does not help Haiku.** Its stacked score is 2.1 points below its
  own stated probability. For the frontier reader, outcome training added
  nothing measurable over the frontier model alone (+2.0 pp, −2.2 to +4.1).
- **Calibration.** Like the frontier model, Haiku states about four to five
  times the true rate. The stacker fixes that for both; Haiku's stacked
  probabilities are slightly worse.
- **Answers.** All 12,362 rows were answered. None was unparseable, refused or
  cut off.
- **Cost.** 6.24 USD for 12,362 rows: 0.0005 USD a PR through the Batches API,
  against 0.016 for the frontier reader through batches.
- **Latency.** Median 1.5 s, 90th percentile 4.1 s, over 200 rows asked one at a
  time. The other rows went through the Batches API, which has no per-request
  latency.

## Kimi K3.1 Pro: pilot only

Model `moonshotai/kimi-k3.1-pro` (open weights, released November 2026),
through OpenRouter pinned to one US endpoint, Wafer (`wafer/us`), with no
fallback. Reasoning effort `high`: the frontier arm's `medium` does not exist
for this model. Moonshot states no knowledge cutoff; the owner accepted an
unverified third-party figure of December 2025, under which every held-out row
is after the cutoff.

A 100-row pilot, 1.25 USD:

- Every request was served by Wafer and every answer parsed against the schema.
- 0.0125 USD a PR. About 90% of that is reasoning output: 1,274 output tokens a
  row, 1,148 of them reasoning.
- Median latency 44 s, 90th percentile 90 s.
- All 12,362 rows would cost about 155 USD. With Haiku that passes the 100 USD
  cap, so the full run was not started and there is no quality number.

At 0.0125 USD a PR, Kimi through this route would save 20% against the frontier
reader through batches (0.016) and 60% against its list price (0.031).

## Method

- **Rows.** The 12,362 development sample rows the frontier reader answered for
  0.2.0: every positive and 2.5% of the negatives. 8,016 are stacker training
  rows and 3,844 are held-out rows, across 12 repos.
- **Request.** The frontier arm's instructions, answer schema, merge-time
  state, output limit and parsing rule are imported from the frozen code
  (`llm_arm`, `jev_state`), not copied. Only the model changes, and what the
  provider's API requires.
- **Recipe.** The frozen 0.2.0 stacker, refitted per reader: a logistic
  regression on the feature model's log-odds and the log-odds of the reader's
  stated probability. Same training rows, held-out rows, weights and
  leave-repo-out folds as `eval_arm5_v2_dev.py`, and the same two-stage
  bootstrap (repos, then rows; 2,000 resamples). No other stacker was tried and
  no prompt was tuned.
- **Check.** The script recomputes the frontier reader on the same folds and
  reproduces the published 0.2.0 numbers: 39.4% stacked, 37.4% stated, Brier
  0.0160, ECE 0.0096.
- **Unanswered rows** (rule fixed before the run; no row needed it): the
  stacked score falls back to the frozen recipe's feature-only logistic, and
  the row is ranked last by stated probability.
- **Spend.** 7.49 USD in total, under a 100 USD cap enforced in code across
  both readers (`cheaper_readers.Budget`).

Target cr-0.2.0, reverted or repaired within 30 days. Numbers are in
`hok-3028-cheaper-readers.json`, written by
`scripts/arbiter/eval_cheaper_readers.py`.

## Running it

```bash
export ANTHROPIC_API_KEY=... OPENROUTER_API_KEY=... HOKUSAI_SCAN_CMD=...
python scripts/arbiter/run_cheaper_readers.py --reader haiku --sync-first 200 --batch
python scripts/arbiter/run_cheaper_readers.py --reader kimi --limit 100
python scripts/arbiter/eval_cheaper_readers.py --readers haiku --pilots kimi \
  --public-out docs/arbiter/hok-3028-cheaper-readers.json
```

Answers go to `~/.hokusai-private/hok-3028-cheaper-readers/<reader>/`. The
caches name repos and must stay outside git and cloud-synced folders.

## Disclosures

- The redacted merge-time state of 12,362 public-repo development PRs was sent
  to the Anthropic API, and of 100 to OpenRouter and Wafer. These are the rows
  already sent to Anthropic for 0.2.0.
- Data terms as read on 2026-11-30: Anthropic does not train on API inputs by
  default. OpenRouter's privacy pages state no default retention period for
  synchronous requests. Wafer's terms state neither a retention period nor a
  position on training, and its privacy policy could not be read.
- This session never opened the evaluation slice file, never listed a folder
  keyed by repo, and printed no development repo name.
- `rework-risk/0.1.0`, `rework-risk/0.2.0`, arms 1–4 and the arm registry are
  unchanged. `run_gate.py` was not run.
