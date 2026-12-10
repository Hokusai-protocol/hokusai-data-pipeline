# Does a text model trained on outcomes get better with more data? The result (HOK-3555)

**Outcome: RISING, credited to outcome training.** Development data only; no public claim.

Inkling-2-Mini, fine-tuned on `cr-0.2.0` outcomes (reverted or explicitly repaired within
30 days), finds more of those PRs as it trains on more repos. Its top-decile capture rises
from 20.3% on 3 repos to 25.6% on 6 and 29.1% on 13. The gain, G, is 8.8 points (95% CI 6.1
to 11.9). The same model without outcome training captures 16.5%.

The trained model is still well below the frontier reader (40.9%) and `rework-risk/0.2.0`
(40.7%). Added to either as a stacker input, it adds nothing measurable.

- Plan, fixed before training: `outcome-model-learning-curve-plan.md`. It holds the limits,
  the design and the change log.
- Pooled numbers: `hok-3555-learning-curve-result.json` (SHA-256 prefix `5d8d9131c213d234`).
- Training finished 2026-12-08. 28 runs, 639M training tokens, 0 USD of model spend.
- The private files, which map hashes to repos, stay in `~/.hokusai-private/hok-3555/`.

## Read this first

These limits come from the plan and apply to every number below.

1. **The model may have seen the outcomes.** Inkling-2-Mini publishes no knowledge cutoff
   and was released on 2026-11-20, after every row here was merged. It may recall what
   happened to some PRs. Comparisons with the frontier reader need PRs merged after
   2026-11-20 with a closed 30-day window. The first such window closes on 2026-12-20.
   That test is HOK-3625.
2. **Smaller sizes also get fewer training steps.** Each example is trained on at most
   once, so the 25% model takes about a quarter of the steps. Part of the rise may come
   from more steps rather than more repos.
3. **Long PRs are cut.** Prompts are capped at 4,000 tokens, and 42% lose the end of their
   diff. The frontier reader saw more of each PR, so part of the gap to it comes from this
   cap.
4. **12 scored repos, 3 folds.** One repo holds about half of the positives. The 25% models
   rest on 3 training repos each.

## 1. The learning curve

Macro top-decile capture at 30 days: the share of positives among the 10% of PRs a model
ranks highest, averaged over repos. Chance is 10%. Each size is the mean of 3 seeds.
Intervals use the two-stage bootstrap (repos, then PRs), 10,000 resamples, seed 0.

| Training repos | Capture | 95% CI | CI, repos only | Seeds 0, 1, 2 |
| --- | --- | --- | --- | --- |
| 25% (3) | 20.3% | 17.9 to 23.2 | 18.3 to 22.1 | 22.5, 18.0, 20.4 |
| 50% (6) | 25.6% | 22.4 to 29.1 | 22.8 to 28.3 | 28.1, 23.6, 25.0 |
| 100% (13) | 29.1% | 26.0 to 32.9 | 26.9 to 31.2 | 28.4, 30.7, 28.2 |

| | Points | 95% CI | CI, repos only |
| --- | --- | --- | --- |
| G, 100% minus 25% | +8.8 | +6.1 to +11.9 | +7.4 to +10.4 |
| Per doubling of training repos (2.1 doublings) | +4.2 | +2.9 to +5.6 | +3.5 to +4.9 |

G is positive for every seed: +5.9, +12.7 and +7.7 points.

## 2. Against existing models, on the same rows and folds

| Model | Capture | 95% CI |
| --- | --- | --- |
| Inkling-2-Mini, untrained (same question) | 16.5% | 12.6 to 20.3 |
| Classical model (arm 2) | 22.2% | 18.5 to 26.4 |
| `claude-haiku-5-5` reader | 28.3% | 23.6 to 32.8 |
| **Inkling-2-Mini, trained on 13 repos** | **29.1%** | **26.0 to 32.9** |
| GLM 5.3 Flash reader | 30.6% | 26.5 to 34.5 |
| `rework-risk/0.2.0` | 40.7% | 34.4 to 45.9 |
| Frontier reader | 40.9% | 35.0 to 45.7 |

At 13 training repos the trained model is about level with the cheaper off-the-shelf readers.
It is about 12 points below the frontier reader.

## 3. Stacking

The `rework-risk/0.2.0` stacker, fitted with the trained model's log-odds as a third input.
Each figure is that stack minus the named model, averaged over seeds.

| Size | Minus frontier reader | 95% CI | Minus `rework-risk/0.2.0` | 95% CI |
| --- | --- | --- | --- | --- |
| 25% | −0.3 | −1.9 to +1.6 | 0.0 | −1.1 to +1.1 |
| 50% | −0.8 | −1.8 to +1.4 | −0.5 | −1.4 to +1.1 |
| 100% | −0.3 | −1.5 to +2.0 | −0.1 | −1.4 to +2.3 |

**Adds to the frontier reader: no.** No interval is above 0.

## 4. Counts

12 scored repos: 12,361 rows, 5,931 positives. 6 training-only repos (the spent HOK-3028
sealed slice, owner's decision): 6,257 rows, 4,008 positives. Rows are every positive and a
hashed 2.5% of negatives, weighted back to each repo's population.

| Training set, per run | Repos | Rows: mean (range) | Positives: mean (range) |
| --- | --- | --- | --- |
| 25% | 3 | 3,794 (1,159 to 5,888) | 2,444 (389 to 3,958) |
| 50% | 6 | 7,929 (4,010 to 11,159) | 4,709 (1,572 to 7,195) |
| 100% | 13 | 14,062 (10,743 to 15,882) | 7,749 (5,566 to 8,985) |

## 5. Cost

| | Value |
| --- | --- |
| Model spend | 0 USD. Only the free Tinker model ID ran |
| Training tokens | 639M over 27 trained runs, plus 1 untrained scoring run |
| Wall time per trained run | 357 minutes on average. The free tier throttles to roughly 2,300 tokens/s |
| Wall time, untrained run | 16 minutes |
| Elapsed | 2026-12-04 19:46 UTC to 2026-12-08 04:57 UTC |
| Server | A temporary AWS instance, owner approved. All its resources were deleted on 2026-12-08 |

Each example costs about 2,930 training tokens for one pass at the 4,000-token cap.

## 6. Same model, no outcome training

| Size | Trained minus untrained | 95% CI | CI, repos only |
| --- | --- | --- | --- |
| 25% | +3.8 | +0.1 to +7.9 | +0.2 to +7.0 |
| 50% | +9.1 | +5.6 to +13.2 | +6.5 to +11.8 |
| 100% | +12.6 | +9.3 to +16.9 | +10.4 to +14.8 |

**Credited to outcome training: yes.** The plan names two readings of the base model.

- **Same yes/no question as the trained models.** Its result is in the table above.
- **The `llm-snap/0.1.0` prompt.** Only 0.25% of its answers stated a usable risk, below
  the plan's 95% bar, so it is not usable.

Under the plan, credit then rests on the first reading alone. The issue's fallback, a
regression on frozen embeddings, is not possible: Tinker offers no embeddings.

## Calibration

Population-weighted, over all scored rows.

| Model | Brier | ECE |
| --- | --- | --- |
| Base rate only | 0.0221 | 0.000 |
| Trained, 25% | 0.0219 | 0.003 |
| Trained, 50% | 0.0217 | 0.005 |
| Trained, 100% | 0.0216 | 0.004 |

The trained models are well calibrated, and their Brier scores are only slightly better
than the base rate's. Positives are rare in the population, so Brier changes little.

## Outcome checks

| Check | Rule | Result |
| --- | --- | --- |
| RISING | G at least 3, CI above 0, 100% above 50% | +8.8, CI +6.1 to +11.9, 29.1% > 25.6%: **met** |
| FLAT, issue's rule | G under 1, or CI upper bound under 3 | not met |
| FLAT, proposed rule | CI upper bound under 5 | not met |
| Floor | 100% above the classical model | 29.1% > 22.2%: passed |
| Credited to outcome training | Trained minus untrained at 100%, CI above 0 | +12.6, CI +9.3 to +16.9: **yes** |
| Adds to the frontier reader | Stack minus frontier at 100%, CI above 0 | −0.3, CI −1.5 to +2.0: **no** |

Both FLAT rules agree, so the outcome is the same under either.

## Doublings to the frontier reader

At 4.2 points per doubling, the curve reaches the frontier reader's 40.9% after **2.9 more
doublings** (95% CI 1.1 to 4.7). That is about 94 training repos (29 to 348), if the curve
keeps its slope.

This is an extrapolation from three points. Limits 1 to 3 above can push it either way:

- Memorized outcomes would make the true curve lower.
- A curve that flattens would put the frontier reader further away.
- A longer prompt cap would raise every point.

## Not done

| Issue item | Status | Why |
| --- | --- | --- |
| 7. Own history only | Deferred | Cut on 2026-12-04 to fit the free tier (plan change log). The code stays |
| Secondary curve, by rows | Deferred | Same reason |
| 8. Split by the model's knowledge cutoff | Not possible | No published cutoff, and no row is newer than the release |
| Larger model at 100% | Left out | It would need a paid model ID |
| 12 leave-one-repo-out folds | 3 folds instead | 12 folds would take about 54 days on the free tier (plan change log) |

## What this means

More repos buy a better outcome-trained text model on this data. The gain comes from outcome
training, not from the base model. Today the model is a cheaper-reader-level ranker. It does
not improve the frontier-reader product.

Two tests decide whether to invest further, and both are in HOK-3625:

- train on a larger corpus (HOK-3612's 200-repo scan) and score on sealed held-out repos;
- score PRs merged after the model's release, which rules out memorized outcomes.

Under the owner's decision of 2026-12-03, no single outcome decides whether to stop this work.
