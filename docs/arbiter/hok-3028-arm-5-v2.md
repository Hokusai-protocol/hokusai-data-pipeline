# Rework Risk arm 5 v2: outcome training on top of a frontier model's reading (HOK-3028)

`rework-risk/0.1.0` does not clearly beat arm 2. Arm 3, a frontier chat model
reading the same merge-time state, ranks far better than either. This document
records the test of whether outcome labels add anything to that reading, and
what was built from it.

## Step 3: the zero-cost check

**Outcome training added nothing measurable over the frontier model alone.**
The stacked model is 5.4 points *below* the model's stated probability on macro
top-decile capture (95% interval −12.7 to +3.6). It does beat arm 2, by 12.6
points (+1.3 to +21.7), which is the condition the owner fixed for going on to
step 4.

No API call was made. The only frontier-model answers are arm 3's cached
development answers: 1,800 PRs, 500 positives, scored by `claude-opus-5-5` on
2026-11-14. Target cr-0.2.0, 30 days. Rows carry arm 3's sample weights. Each
development repo is held out in turn. Numbers are macro averages over repo and
period cells with at least 10 answered positives: 6 repos, 12 cells, 1,470 rows
and 455 positives. They come from `scripts/arbiter/eval_arm5_v2_step3.py`, which
wrote `hok-3028-arm-5-v2-step3.json`. The arms, folds, metrics and decision rule
were written in that script before its first run.

| Arm | Capture, both periods | After cutoff | Before cutoff | Brier | ECE |
| --- | --- | --- | --- | --- | --- |
| a. Arm 2 `jit_gbm` | 25.1% | 28.8% | 21.4% | 0.0203 | 0.0201 |
| b. `rework-risk/0.1.0` | 30.2% | 36.4% | 24.0% | 0.0198 | 0.0184 |
| c. Frontier model's stated probability | 43.1% | 45.0% | 41.1% | 0.0286 | 0.0818 |
| d. Stacked, outcome-trained | 37.7% | 39.4% | 36.0% | 0.0206 | 0.0140 |

Brier and ECE are over both periods. Chance for capture is 10%.

Paired differences in macro top-decile capture, with 95% intervals (2,000
resamples of repos, then of rows within each cell):

| Difference | Both periods | After cutoff | Before cutoff |
| --- | --- | --- | --- |
| d − a | +12.6 pp (+1.3 to +21.7) | +10.6 pp (−6.9 to +27.4) | +14.5 pp (−0.5 to +26.3) |
| d − b | +7.5 pp (−4.0 to +18.1) | +3.0 pp (−14.2 to +20.5) | +12.0 pp (−2.4 to +24.0) |
| d − c (the thesis number) | −5.4 pp (−12.7 to +3.6) | −5.6 pp (−15.9 to +5.7) | −5.1 pp (−16.0 to +7.6) |

Paired differences in calibration, both periods:

| Difference | Brier | ECE |
| --- | --- | --- |
| d − a | +0.0003 (−0.0015 to +0.0035) | −0.0061 (−0.0109 to −0.0001) |
| d − b | +0.0007 (−0.0007 to +0.0038) | −0.0044 (−0.0083 to −0.0005) |
| d − c | −0.0080 (−0.0121 to −0.0034) | −0.0677 (−0.0792 to −0.0520) |

What the numbers say:

- **Ranking.** Training on outcomes did not improve on the model's own ranking.
  d is below c in 9 of 12 cells. The interval includes zero, so "no measurable
  gain" is the supported statement, not "a loss".
- **Calibration.** Outcome labels do fix the model's probabilities. Its stated
  probability averages about 10% against a base rate near 2%. A one-input
  logistic regression on it, which leaves the ranking unchanged, gives Brier
  0.0193 and ECE 0.0130. That is the whole calibration gain; the stacker adds
  nothing to it.
- **The `feature.*` columns add nothing next to the model's outputs.** A stacker
  with no `feature.*` input scores 37.9%, level with d (difference −0.2 pp,
  −3.4 to +1.9).
- **Sensitivity.** One joint gradient boosting on the raw columns plus the
  model's outputs scores 35.9%, and one joint logistic regression 30.1%. Both
  are below c.
- **The gain over arm 2 comes from the frontier model.** c alone is 17.9 points
  above arm 2 (+4.5 to +27.6).

Limits:

- The stacker was trained on about 800 answered rows from the other repos. A
  larger training sample may do better; step 4 tests that.
- After the cutoff the folds follow pre-registration §4 in full: every fitted
  part sees only rows whose label window closed before the period starts.
  Before the cutoff no earlier answers exist, so the stacker sees other repos'
  rows from the same period. The after-cutoff column is the honest one.
- Six repos carry the macro averages, so intervals are wide.
