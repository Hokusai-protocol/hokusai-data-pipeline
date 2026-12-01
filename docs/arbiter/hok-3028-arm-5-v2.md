# Rework Risk arm 5 v2: outcome training on top of a frontier model's reading (HOK-3028)

Arm 5 has a second frozen version, `rework-risk/0.2.0`, registered in
`ARM_FACTORIES` as `hok-3028-rework-risk-v2`, variant `rework_risk_v2`, role
`arm5`. `rework-risk/0.1.0` stays registered. The owner lists one of the two
when the gate is scored.

**Outcome training added nothing measurable over the frontier model alone.** On
development data v2 is 2.0 points above the frontier model's stated probability
on macro top-decile capture, with a 95% interval of −2.2 to +4.1. After the
model's knowledge cutoff it is 1.7 points below (−9.7 to +6.4). v2 ranks well
because the frontier model ranks well. What the labels add is calibration.

**v2 clears arm 2 on development data:** +19.2 points over `jit_gbm` (+7.2 to
+27.2), higher in 12 of 12 repos. **It does not reach +10 points and 1.25× over
arm 4** on the rows arm 4 has answered: +4.9 points (−13.5 to +22.8), ratio
1.13. That sample is small.

Step 3 below is the zero-cost check that came first. Step 4 is the build.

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

## Step 4: `rework-risk/0.2.0`

### What it is

1. **Reading.** Arm 3's request, unchanged: the `jev-state/0.1.0` merge-time
   state with the same redaction and truncation, the same prompt and schema,
   `claude-opus-5-5` at effort `medium` (`llm_arm`, `llm-snap/0.1.0`).
2. **Feature model.** Arm 2's gradient boosting on the `feature.*` columns, on
   every training row.
3. **Stacker.** A logistic regression on two inputs: the feature model's
   log-odds and the log-odds of the model's stated probability. It is fitted on
   every training positive and 2.5% of the training negatives, chosen by a
   seeded hash and weighted back to the population. The feature model's
   log-odds for those rows come from models that never saw the row's repo.
   Fitting it on training rows is the only calibration; nothing is fitted on
   evaluation rows.
4. **A row the model cannot answer** gets a one-input logistic regression on
   the feature model's log-odds. No development row needed it.

The 14 answers are still requested, because the request is arm 3's, but the
frozen stacker does not read them. `frozen_sha256()` covers every setting and
arm 3's own hash, and is pinned in the tests:
`f2830f71ba6d5ece63e274a41aae7d04e669323412a056c8ce24853e63156f6a`.

### Development results

Folds are those of 0.1.0: each of the 12 development repos is held out in turn,
arms are fitted on the other repos' rows whose 30-day label window closed by
2026-02-01, and scored on the held-out repo's merges from 2026-02-01 to
2026-08-01. Target cr-0.2.0, 30 days, no dependency-bot PRs.

v2 needs one model answer per scored row, so every arm is compared on the
answered sample: all 1,728 positives and 2,116 of the negatives in that period
(3,844 rows), weighted back to 86,477 PRs. The stacker trained on 8,016 answered
rows. Metrics are arm 3's weighted forms of the `baselines.py` metrics, macro
over repos with at least 10 positives. Numbers are in
`hok-3028-arm-5-v2-dev-results.json`, from `scripts/arbiter/eval_arm5_v2_dev.py`.

Because of the sample and the weights, these numbers are not the same estimate
as the 0.1.0 table in `hok-3028-arm-5.md`, which scored every row.

| Arm | Macro capture, all | After cutoff | Before cutoff | Brier | ECE |
| --- | --- | --- | --- | --- | --- |
| Arm 5 `rework-risk/0.2.0` | 39.4% | 45.3% | 38.0% | 0.0160 | 0.0096 |
| Arm 3, stated probability | 37.4% | 47.0% | 35.9% | 0.0256 | 0.0807 |
| Arm 5 `rework-risk/0.1.0` | 23.5% | 37.2% | 21.9% | 0.0165 | 0.0162 |
| Arm 2 `jit_lr` | 21.0% | 32.8% | 18.2% | 0.0168 | 0.0171 |
| Arm 2 `jit_gbm` | 20.2% | 24.7% | 18.0% | 0.0171 | 0.0192 |

Brier and ECE are over all rows. "After cutoff" is merges after 2026-06-30: 579
rows, 263 positives, 6 repos with enough positives. It is the column to quote.
Per-repo capture for v2 over all rows: minimum 30%, quartiles 36%, 38% and 43%,
maximum 51%.

v2 minus each arm, paired bootstrap over repos and rows, 2,000 resamples:

| Against | All rows | Repos v2 higher | After cutoff | Before cutoff |
| --- | --- | --- | --- | --- |
| Arm 3, stated probability | +2.0 pp (−2.2 to +4.1) | 7 of 12 | −1.7 pp (−9.7 to +6.4) | +2.1 pp (−1.6 to +4.6) |
| Arm 2 `jit_gbm` | +19.2 pp (+7.2 to +27.2) | 12 of 12 | +20.6 pp (−4.7 to +36.7) | +20.0 pp (+7.9 to +27.1) |
| Arm 2 `jit_lr` | +18.4 pp (+7.2 to +25.5) | 12 of 12 | +12.5 pp (−11.8 to +33.2) | +19.7 pp (+8.2 to +25.7) |
| `rework-risk/0.1.0` | +15.9 pp (+4.0 to +24.3) | 11 of 12 | +8.1 pp (−16.1 to +30.9) | +16.0 pp (+5.8 to +25.3) |
| Arm 1 `trivial_lr` | +21.2 pp (+10.6 to +28.1) | 12 of 12 | +17.6 pp (−7.5 to +41.4) | +19.0 pp (+9.2 to +26.5) |

Against the gate's rules:

- **Table stakes.** Over all rows v2 beats every arm-1 and arm-2 variant with
  the interval above zero. After the cutoff alone, with 6 repos, most of those
  intervals include zero.
- **Arm 4 (Jev steelman).** Arm 4 had answered a random development sample.
  On the rows both arms have (477 rows, 235 positives, 6 repos), v2 has 42.6%
  and arm 4 has 37.7%: +4.9 pp (−13.5 to +22.8), ratio 1.13, higher in 3 of 6
  repos. The gate needs +10 pp and 1.25×. v2 does not reach them here, and the
  interval is too wide to say whether it would on more rows.
- **Calibration against arm 4** is inside both margins on those rows: the upper
  bound of the Brier difference is +0.0001 (limit +0.002) and of the ECE
  difference +0.0059 (limit +0.01).
- **Against arm 3,** labels fix calibration: Brier −0.0096 (−0.0117 to −0.0075)
  and ECE −0.071 (−0.078 to −0.061).

### What was tried

Six stackers in two families, selected on macro top-decile capture over all
folds, as fixed before the run. Differences are against arm 3.

| Stacker | Capture, all | After cutoff | Minus arm 3, all |
| --- | --- | --- | --- |
| **Logistic** | | | |
| Feature model + stated probability (frozen) | 39.4% | 45.3% | +2.0 pp (−2.2 to +4.1) |
| Stated probability + composite + 14 answers | 37.9% | 49.7% | +0.4 pp (−5.8 to +5.9) |
| Feature model + stated probability + composite + 14 answers | 37.4% | 46.9% | −0.0 pp (−6.5 to +5.6) |
| Stated probability only | 37.3% | 47.7% | −0.1 pp (−1.3 to +2.5) |
| **Gradient boosting** | | | |
| Raw `feature.*` columns + all model outputs | 37.0% | 41.7% | −0.4 pp (−6.9 to +6.1) |
| Feature model + all model outputs | 34.4% | 40.0% | −3.1 pp (−7.6 to +4.3) |

All six are within noise of arm 3. The frozen one won the selection rule; its
after-cutoff number is the lowest of the logistic four. Six variants were
compared on the same folds, so its +2.0 is, if anything, optimistic.

### What this means for the gate

- With v2, arm 5 differs from arm 4 in two ways: it is trained on outcomes, and
  it reads the text with a stronger model than Jev. A win over arm 4 could not
  be credited to outcome training alone. The comparison that isolates outcome
  training is arm 3 against arm 5 (pre-registration §7), and on development
  data that difference is not measurable.
- The pre-registration change-log entry that allows a frontier model as arm 5's
  reader is drafted in hokusai-sdk and is the owner's to merge.

### Cost

| Run | Requests | USD |
| --- | --- | --- |
| Development sample at list price | 3,025 | 146.71 |
| Development sample through the Batches API | 7,794 | 140.50 |
| Reused from arm 3's cache | 1,543 | 0 |
| **Total spent (cap 500)** | | **287.21** |

A request costs 0.049 USD at list price for a positive and 0.031 for a random
negative, so a random row costs about **0.031 USD, or 0.016 through the Batches
API** (`HOK3028_V2_BATCH=1`). At the gate v2 asks about every evaluation row
and about any training-sample row not yet cached. Development rows are cached,
so the gate's cost is close to the evaluation row count times that price.
Arm 3's gate answers are read from its cache and not paid for twice.

### Running it at the gate

```bash
export ANTHROPIC_API_KEY=... HOK3028_V2_MAX_USD=<cap> HOK3028_V2_BATCH=1
python scripts/arbiter/run_gate.py score \
  --arms hok-3024-baselines,hok-3027-frontier-llm,hok-3026-jev-steelman,hok-3028-rework-risk-v2,<arm 6> \
  --content-root ~/hokusai-data/arbiter-corpus ...
```

- `HOK3028_V2_MAX_USD` is required: there is no default spend. It covers every
  request the arm makes in the run. If the cap stops a run, the arm raises
  instead of returning part of the rows; running again resumes from the cache.
- Batches are sized by reserving 0.0375 USD a row, because a batch's price is
  known only when it returns. Most batches finish within an hour; the limit is
  a day. A run that stops while waiting collects the same batches next time.
- Answers go to `HOK3028_V2_CACHE` (default
  `~/.hokusai-private/hok-3028-arm5-v2/llm-scores.jsonl`). The cache names
  repos and must stay outside git and cloud-synced folders.
- Needs the `anthropic` package from `requirements-arbiter.txt`.

### Rehearsal

`HOK3028_V2_OFFLINE=1 run_gate.py rehearse --until 2026-08-01 --stand-ins --arms
hok-3024-baselines,hok-3028-rework-risk-v2 --content-root <corpus>` runs with
`rework_risk_v2` in the arm-5 role and arm 2 `jit_lr` standing in for arm 4.

**The rehearsal proves the plumbing only. Its outcome is not evidence.** A real
rehearsal would ask the model about roughly 45,000 rows, about 1,400 USD at list
price, so it was run offline: no request is made, and a row with no cached
answer gets the feature-only fallback. Every positive has a cached answer and
97.5% of the negatives do not, so positives are scored by a much stronger model
than negatives and the ranking is inflated. The runner printed COMPELLING; that
line means nothing. Offline, the arm reports the version `rehearsal-only`, which
the runner refuses on the sealed slice.

### Arm 4's gate adapter

Arm 4 had no gate adapter. `src/arbiter/jev_gate.py` adds one, registered as
`hok-3026-jev-steelman`, role `arm4`, version `jev-qs/0.1.0`. It decides nothing
about arm 4: the question set, state rules, weights and gate score are the
frozen ones.

- Score: `steelman_composite`, uncalibrated, for ranking.
- Probability: isotonic regression fitted on training rows only.
- A row Jev cannot score gets the median composite of the training rows.
- One choice is new and is the owner's to confirm: the isotonic step is fitted
  on the training rows Jev has already answered (the 40,000-row random
  development sample in `HOK3026_CALIBRATION_CACHE`), and no training row is
  sent to Jev at the gate. Scoring all 169,000 training rows instead would cost
  about 45 USD.

### Disclosures

- This session never opened the evaluation slice file, never listed a folder
  keyed by repo, and printed no development repo name.
- The redacted merge-time state of 10,819 development PRs was sent to the
  Anthropic API, as the owner authorized for this step.
- Private caches are under `~/.hokusai-private/hok-3028-arm5-v2/`.
