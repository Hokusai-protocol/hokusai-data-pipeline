# Rework Risk gate result (HOK-3028)

**Outcome: TIE.** Scored once on the sealed evaluation slice on 2026-12-01.

Arm 5 (`rework-risk/0.2.0`) finds more of the PRs that were later reverted or
repaired than arm 4 (the Jev steelman) does: 35.1% against 25.4% in the top
decile, a difference of 9.8 points. The gate asks for at least 10. Every other
condition is met. Under the pre-registration a difference above 0 and under the
threshold is a TIE, and a TIE carries no launch number.

Outcome training added nothing measurable over the frontier model alone. Arm 5
reads the PR with a stronger model than Jev, so its lead over arm 4 can't be
credited to outcome training (pre-registration change log, 2026-12-01).

- Pooled numbers: `hok-3028-gate-result.json` (SHA-256 prefix `72fa8b47b657c35d`).
- Code: commit `756a503`, clean tree. 10,000 resamples, seed 0.
- Rules: `hokusai-sdk/docs/arbiter/rework-risk-preregistration.md`.
- The private record, with per-repo numbers, stays in `~/.hokusai-private/hok-3028-gate/`.

## The slice

6 repos, 28,866 primary rows (dependency bots excluded) and 1,390 positives.
The target is `cr-0.2.0`: reverted or explicitly repaired within 30 days.
The power check passed (at least 5 repos and 500 positives).

## The gate conditions

All figures are macro top-decile capture: the share of positives among the
10% of PRs each arm ranks highest, averaged over repos. Chance is 10%.

| Condition | Needed | Result | Met |
| --- | --- | --- | --- |
| Arm 5 minus arm 4 | at least 10 pp | +9.8 pp | no |
| 95% CI lower bound of the difference | above 0 | +4.1 pp (CI +4.1 to +17.1) | yes |
| Ratio, arm 5 to arm 4 | at least 1.25 | 1.39 | yes |
| Repos where arm 5 is higher | at least two thirds | 6 of 6 | yes |
| Arm 5 beats every arm-1 and arm-2 variant | CI lower bound above 0 | all 7 | yes |
| Calibration no worse than arm 4 | Brier +0.002, ECE +0.01 | inside both | yes |

The difference is 0.2 points under the threshold. The threshold was fixed
before any arm was built, so the outcome stands as TIE.

## The arms

| Arm | Capture | Arm 5 minus it (95% CI) |
| --- | --- | --- |
| Arm 5, `rework-risk/0.2.0` | 35.1% | |
| Arm 4, Jev steelman | 25.4% | +9.8 pp (+4.1 to +17.1) |
| Arm 2, `jit_gbm` | 24.8% | +10.4 pp (+3.9 to +17.8) |
| Arm 2, `jit_lr` | 24.0% | +11.2 pp (+4.7 to +18.6) |
| Arm 1, `trivial_lr` | 21.3% | +13.9 pp (+6.6 to +22.3) |
| Arm 1, files touched | 20.7% | +14.4 pp (+7.4 to +22.6) |
| Arm 1, lines touched | 19.7% | +15.4 pp (+8.1 to +23.4) |
| Arm 1, file commits in 90 days | 16.5% | +18.6 pp (+10.2 to +28.4) |
| Arm 1, author's prior commits | 8.3% | +26.8 pp (+19.7 to +35.6) |

- **Arm 4 is level with arm 2.** The steelman captures 25.4% and the classical
  model 24.8%.
- **Precision in the top decile:** 12.9% for arm 5 and 9.8% for arm 4, against
  a base rate of 4.8% in the slice.

### Calibration

| | Arm 5 | Arm 4 | Difference (95% CI) | Margin |
| --- | --- | --- | --- | --- |
| Brier | 0.0399 | 0.0405 | −0.0009 to −0.0003 | +0.002 |
| ECE | 0.0248 | 0.0267 | −0.0075 to +0.0042 | +0.01 |

## Secondary questions (reported, never gating)

**Arm 3 against arm 5, on arm 3's sample** (2,931 rows, 96 positives). Arm 3
is the frontier model's stated probability, with no outcome training.

| | Arm 3 | Arm 5 | Arm 5 minus arm 3 (95% CI) |
| --- | --- | --- | --- |
| Capture | 37.4% | 35.2% | −10.0 to +6.8 pp |
| Brier | 0.0445 | 0.0364 | |
| ECE | 0.082 | 0.027 | |

- **Ranking:** no measurable difference, as on development data.
- **Calibration:** arm 5's probabilities are much closer to the observed rates.
- **After the knowledge cutoff (2026-06-30):** 546 rows and 9 positives. Both
  arms capture 43.8%. Nine positives are too few to say anything, so there is
  no usable after-cutoff number from this slice.

**Dependency bots:** 297 rows and 7 positives. Too few to read.

**Not run:** arm 6 (not built; see the 2026-12-01 change-log entry) and the
14- and 60-day horizons.

## Label-noise diagnostic (TIE branch)

The pre-registration sends a TIE to this check: compare the target with the
HOK-3269 human labels. Under the event reading pinned on 2026-11-13,
`cr-0.2.0` scores 94.5% against the auditor's labels, above the 0.80 floor.
The labels are not too noisy, so the pre-registered reading is "snap judgment
suffices at 30 days".

That reading matches what the arms show. The model that did best, arm 5, gets
its ranking from a frontier model's snap judgment of the PR. Outcome labels
improved its probabilities and not its ranking.

## Development against sealed

| | Development (12 repos) | Sealed slice (6 repos) |
| --- | --- | --- |
| Arm 5 | 39.4% | 35.1% |
| Arm 4 | 21.8% | 25.4% |
| Difference | +17.6 pp (+6.2 to +23.3) | +9.8 pp (+4.1 to +17.1) |
| Ratio | 1.80 | 1.39 |

The development difference was larger. The stacker was selected on those
folds, and six repos give a wide interval; the sealed figure is the one to use.

## What may and may not be said

- **May:** the measured figures above, with the outcome named as TIE. For
  example: on six held-out repos, Rework Risk's top decile held 35% of the PRs
  later reverted or repaired, against 25% for a question-based steelman and
  25% for a classical predictor.
- **May not:** call the gate passed, quote a pre-registered launch number, or
  credit the lead to outcome training.
- **No rerun.** The slice is scored once (§8.1). A new claim needs a new
  evaluation slice.
