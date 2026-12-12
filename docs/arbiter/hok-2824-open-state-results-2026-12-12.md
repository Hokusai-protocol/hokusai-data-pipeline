# Rework Risk on open PRs: results (HOK-2824), 2026-12-12

**Decision: go without flags.** Scoring an open PR ranks as well as scoring it at merge, the
reader is stable enough, and almost every PR gets a score. But on the held-out repos the
0.0508 threshold flags 23% of PRs, not 10%. Precision is also 0.05 pp short of twice the
base rate. Both problems are already present at merge, so they come from the threshold
moving to new repos, not from the open state. HOK-2833's pilot shows the probability and
band only. The threshold is recalibrated on non-held-out repos before any flag is shown.

The criteria were frozen before any open-state score was compared with an outcome:
`docs/arbiter/hok-2824-open-state-criteria.md`, SHA-256 `4513c460…f3fb824`. The evaluation
checked that hash.

## Run

| | |
| --- | --- |
| Model | `rework-risk/0.2.0`, SHA-256 `6d35213a…2113`, threshold 0.050781568374541806 |
| Rows | HOK-3612 snapshot `hok-3612-315f4f0c922f`, held-out view: 19 repos, 24,501 PRs |
| Sample | 3,048 rows, 737 positives (every positive, 10% of negatives, weighted back) |
| Macro capture | 13 repos with at least 10 sampled positives |
| Open rows | `open-rows.parquet`, SHA-256 `a5e69933…79ea`; 49,002 rows (both points) |
| Intervals | two-stage bootstrap, 10,000 resamples, seed 0 |
| Re-read | 300 rows, chosen by identity hash; USD 6.78 (cap 15) |

Code: `src/arbiter/rework_open_replay.py`, `scripts/arbiter/rework_open_replay.py`
(`prepare`, `reread`, `evaluate`). The private output, including per-repo numbers, is in
`~/.hokusai-private/hok-2824/evaluation.json`.

## Criteria (on `final_head`)

| | Criterion | Result | Pass |
| --- | --- | --- | --- |
| C1 | Capture ≥ merge − 5 pp, 95% lower bound > 15% | 29.1% vs merge 28.6%; CI 22.1–38.0% | ✅ |
| C2 | Flag rate 5–20% | 22.6% | ❌ |
| C3 | Precision ≥ 2× base rate | 5.97% vs 2 × 3.01% = 6.02% | ❌ |
| C4 | Predicted over observed 0.67–1.5, ECE ≤ 0.02 | 1.22; 0.0065 | ✅ |
| C5 | No-score ≤ 2%, errors ≤ 1% | 0.02%: 4 errors in 24,501, no abstentions | ✅ |
| C6 | Re-read flag agreement ≥ 90% | 92.0% | ✅ |

## Full model (features and reading)

| Point | Top-decile capture | 95% CI | Minus merge | 95% CI | Flag rate | Capture at threshold | Precision | Pred / obs | Slope |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| merge | 28.6% | 21.7–37.6 | — | — | 23.0% | 45.5% | 5.93% | 1.23 | 0.54 |
| final_head | 29.1% | 22.1–38.0 | +0.4 pp | −2.1 to +2.3 | 22.6% | 44.9% | 5.97% | 1.22 | 0.54 |
| pre_merge | 28.9% | 22.0–37.6 | +0.2 pp | −0.4 to +1.1 | 23.2% | 45.5% | 5.90% | 1.23 | 0.54 |

Chance capture is 10%. The weighted base rate is 3.0%; 0.2.0 was fitted where it was 4.8%.

**Findings**

- **The open state costs nothing measurable.** Final-head capture is within 2.3 pp of merge
  capture at 95%. Calibration is unchanged.
- **The reading carries the open state.** Without it, the feature model loses 4.5 pp at the
  final head (17.0% → 12.6%, CI −8.5 to +0.8). On all 24,501 rows it loses 2.4 pp
  (15.0% → 12.7%). Reviews, approvals and ages are missing or younger before merge, and the
  features lean on them. The reader looks at the diff, title and body, which change little.
- **The threshold does not transfer to these repos.** At merge, 23% of PRs are flagged
  against a 10% design, and the slope of 0.54 says the high scores are too high. This is
  a calibration shift between the 12 training repos and the held-out repos. The open state
  does not cause it. Mean predicted over observed (1.22) and equal-width ECE (0.007) still
  pass. At a 3% base rate, equal-width bins put almost every row in the first bin, so ECE
  is a weak check here. The slope shows the miscalibration more clearly.
- **This is 0.2.0's first measurement on HOK-3612's held-out repos.** At merge it captures
  28.6%, against 35.1% on the sealed HOK-3028 gate slice.

## Re-read (C6)

300 rows were read again at their final-head state, with the same reader
(`llm-snap/0.1.0`, `claude-opus-5-5`).

| Rows | Count | Flag agreement | Median abs. change in probability |
| --- | --- | --- | --- |
| All | 300 | 92.0% | 0.002 |
| Prompt byte-identical to the merge-time prompt | 242 | 91.3% | 0.002 |
| Prompt changed (title, body or diff differed at final head) | 58 | 94.8% | 0.002 |

Most disagreement comes from the reader's own noise. In 242 of 300 rows the prompt did not
change, and those rows disagree as often as the changed ones. All 24 flips are near the
threshold: both probabilities lie within 0.034 of 0.0508 (median 0.016). Reusing the merge-time reading in
the main evaluation is therefore a fair stand-in for a fresh read.

## July 2026 (after the reader's knowledge cutoff)

981 rows, 248 positives. Five repos have at least 10 July positives.

| | July | Whole cohort |
| --- | --- | --- |
| Macro capture, final head (5 repos vs 13) | 18.3% | 29.1% |
| Macro capture, the cohort on July's 5 repos | — | 23.8% |
| Pooled capture, final head | 19.4% | 22.0% |
| Pooled capture, merge | 19.0% | 22.3% |

By the rule frozen in the criteria (more than 10 pp below the cohort), **the result is
provisional.** About half of the gap comes from which repos have July positives: on the
same five repos the whole cohort scores 23.8%. Pooled, July is 2.6 pp below. July is as low
at merge as at final head, so this is about the reader's cutoff or the repos, not the open
state. HOK-2833's prospective outcomes settle it.

## Next

1. HOK-2833's shadow pilot shows the probability and band, with no advisory flag.
2. Recalibrate the threshold on non-held-out repos. One way is to refit the 0.2.0 stacker's
   calibration, or to set the flag at a fixed top share per repo, on the HOK-3612 primary
   training view. Then check it again on these held-out repos, without retuning on them.
3. Rerun this evaluation, with the same frozen criteria, on the recalibrated threshold,
   and on HOK-2833's prospective rows once their 30-day labels mature.
