# HOK-3625 result on held-out repos: outcome training on 174 repos

Scored once on 16 December 2026, by the rules in
[the plan](hok-3625-outcome-model-200-repo-plan.md). The numbers are in
[`hok-3625-held-out-result.json`](hok-3625-held-out-result.json). This is the held-out-repo
result. The new-PR result, which judges the comparison with the frontier reader, follows in late
January 2027 with the same models and rules.

## Headline

- **RISING, under both rules.** The gain G (100% minus 25% of training repos) is 8.9 points,
  95% interval 4.2 to 14.1. Capture rises by 4.4 points per doubling of training repos (2.1 to
  7.0). That is the same slope HOK-3555 measured on 3 to 13 repos: the difference is 0.2 points
  (−2.5 to 3.2).
- **The gain comes from outcome training.** The model trained on 100% of repos beats the
  untrained model by 12.0 points (4.6 to 20.3).
- **Level with the frontier reader, not shown ahead or behind.** The pooled model is 0.8 points
  above the frontier reader (frontier minus pooled −0.8, interval −4.5 to 5.8). By the plan's
  rule that is UNCLEAR: "reaches" needs the interval's upper bound under 3 points. On held-out
  repos this is reported, not claimed; the new-PR set decides it.
- **Better calibrated than the frontier reader.** Expected calibration error is 0.005 to 0.008
  for every trained model, against 0.119 for the frontier reader.

## Capture in the top decile

Thirteen held-out repos with at least 10 positives; 2,643 sampled rows, 715 positives, each row
weighted back to its repo's population. Intervals resample repos, then PRs within repos.

| Model | Capture | 95% interval | Seeds |
| --- | --- | --- | --- |
| Untrained Inkling 2 Mini | 15.7% | 10.5 to 21.2 | |
| Classical model, refit on the 175 training repos | 21.1% | 14.5 to 28.1 | |
| Trained, 25% of repos (43) | 18.8% | 13.9 to 24.6 | 14.4, 21.4, 20.6 |
| Trained, 50% of repos (87) | 21.5% | 16.3 to 26.1 | 24.0, 22.2, 18.2 |
| Trained, 100% of repos (174) | 27.7% | 21.0 to 35.0 | 28.8, 29.2, 25.0 |
| Pooled model (187 repos, about 14,500 positives) | 29.2% | 22.0 to 37.3 | 26.9, 29.5, 31.2 |
| Frontier reader (`claude-opus-5-5`) | 28.4% | 22.6 to 37.8 | |
| `rework-risk/0.2.0`, frozen | 28.6% | 21.9 to 37.5 | |

## The plan's other questions

| Question | Answer |
| --- | --- |
| Floor: 100% above the classical model? | Yes, 27.7% against 21.1% |
| Consistent with HOK-3555's slope? | Yes |
| Credited to outcome training? | Yes |
| Does pooling help? | Not shown: pooled minus 100% is 1.5 points (−3.2 to 6.1), for three times the positives |
| Does a stack add to the frontier reader? | No: 1.0 points (−5.9 to 6.1) |

Brier scores: 0.0286 for the 100% and pooled models, 0.0288 classical, 0.0298 `0.2.0`, 0.0513
frontier reader, 0.0292 for the base rate alone.

## How to read it

- **More repos help; more rows from the same repos helped less.** Along the main curve, repos and
  positives grow together, and each doubling adds about 4.4 points. The pooled model tripled the
  positives but added only 13 repos, and its gain is small and uncertain. Repo variety looks like
  the driver. This is one comparison, and the added rows were also older, so it is a lead to
  test, not a finding.
- **The frontier reader scores lower on these repos than elsewhere.** 28.4% here, against 37.4%
  on the sealed slice and 40.9% on HOK-3555's development rows. Capture levels depend on the
  repos. Compare models on the same rows, and quote any level with its dataset.
- **Seeds vary by 4 to 7 points at one size.** A single training run is a noisy estimate of a
  model's quality. Promotion decisions should use more than one seed or a wide enough sample.
- **Possible recall.** Inkling 2 Mini was released on 20 November 2026 and every row here is
  older. It may have seen some outcomes in pretraining. The untrained model scored only 15.7%,
  but only the new-PR set rules this out.

## What it took

| Item | Amount |
| --- | --- |
| Runs | 13: the untrained model, 3 sizes × 3 seeds, the pooled model × 3 seeds |
| Wall time | 4.1 days on Tinker's free tier (11 to 15 December 2026), no retries |
| Time per run | About 4 hours at a repo size, about 20 hours for a pooled run |
| Prompt tokens per row | 6,045 on average, cap 16,000; 8.8% of prompts reached the cap |
| Tinker cost | $0 (free tier) |
| Frontier reading of 3,048 held-out rows | $70.77 through the Batches API, about $0.023 a row |
| Temporary AWS server | About $1 a day for 6 days |

## Weights kept

Every trained run's best weights are kept on Tinker without expiry, and downloaded with
checksums to the owner's machine (about 18 GB). Each kept sampler rescored 10 held-out rows
within 0.05 log-odds of its first scores; all moved by 0.0. The pooled model is the one carried
forward. A future model retrains from the base model on all labelled data, so each model's data
stays known.
