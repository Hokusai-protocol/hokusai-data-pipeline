# Flag threshold for the fine-tuned Rework Risk model: result (HOK-3659), 2026-12-17

**Decision: go. All six HOK-2824 criteria pass at a threshold of 0.0416.** No flag can be shown
yet: the API serves `rework-risk/0.2.0` and cannot call this model.

The [plan](hok-3659-flag-threshold-plan.md) was frozen (SHA-256 `04053ead…15701ef`, commit
`418b6b6`) before any threshold row was scored. The held-out repos were measured once, after
the threshold was written. Numbers: [`hok-3659-flag-threshold-result.json`](hok-3659-flag-threshold-result.json).

| | |
| --- | --- |
| Model | HOK-3625's pooled model, mean log-odds of seeds 0, 1 and 2, Tinker paid tier |
| Threshold | **0.041633** (95% interval 0.0377 to 0.0457) |
| Set on | 2,000 PRs the model never trained on, from 172 training repos |
| Checked on | HOK-2824's sample: 19 held-out repos, 3,048 PRs, 737 positives |
| Threshold record | private `hok-3659/threshold.json`, SHA-256 `6b6fb5c86b323d7930dd3fd19169453f9f03ef624c7185ca8b8a847fe74024a9` |

## Criteria (on `final_head`)

The 0.2.0 column is HOK-2824's result on the same PRs, at its own threshold of 0.0508.

| | Criterion | Fine-tuned | Pass | 0.2.0 |
| --- | --- | --- | --- | --- |
| C1 | Capture ≥ merge − 5 pp, lower bound > 15% | 31.1% vs merge 30.6%; CI 22.3–39.5% | ✅ | 29.1% ✅ |
| C2 | Flag rate 5–20% | 13.4% | ✅ | 22.6% ❌ |
| C3 | Precision ≥ 2× base rate | 8.76% vs 2 × 3.01% | ✅ | 5.97% ❌ |
| C4 | Predicted over observed 0.67–1.5, ECE ≤ 0.02 | 0.74; 0.0078 | ✅ | 1.22; 0.0065 ✅ |
| C5 | No-score ≤ 2%, errors ≤ 1% | 0.02% | ✅ | 0.02% ✅ |
| C6 | Re-read flag agreement ≥ 90% | 99.3% | ✅ | 92.0% ✅ |

## Findings

- **Flags are more selective.** A flagged PR was reworked 2.9 times as often as the average PR.
  Flags catch 39% of reworked PRs. 0.2.0 caught 45%, by flagging 1.7 times as many PRs.
- **The slope is 1.07**, against 0.54 for 0.2.0. High scores are no longer too high, so no slope
  correction is needed on this evidence.
- **Probabilities run low on these repos.** The model predicts 2.2% on average and 3.0% happened.
  The ratio of 0.74 passes but is near the 0.67 limit. HOK-3709 should publish observed rates
  beside the probability.
- **The flag rate varies by repo.** The median repo has 10% flagged, the middle half 5% to 12%,
  the extremes 0% and 52%. The repo at 52% has a base rate of 8.6%. A per-repo rank (HOK-3707)
  is still useful.
- **The ranking gain is not established.** 31.1% against 0.2.0's 29.1% is well inside the noise.

## Computed after the result was seen

Resampling whole repos 10,000 times at the fixed threshold gives a flag rate of 7.6% to 20.4%
and a precision of 2.3 to 3.9 times the base rate. The upper end of the flag rate touches C2's
limit, so another set of repos could land just above 20%.

## Tinker's scores changed between 13 and 15 December

Free-tier scores of seeds 0 and 1 (12–13 December) differ from today's paid scores on every prompt
over about 8,200 tokens, and on no shorter one. Seed 2's free scores (15 December) match today's
exactly on all 3,048. The likely cause is a change in the service, not the tier. The mean shift is
0.04 log-odds, the largest 0.71. Repeat scoring today is exact. The threshold and the check both
use current scores. Serving needs a fixed set of prompts rescored regularly, to catch the next
change.

## Limits

- Every PR predates the base model's release on 20 November 2026, so recall of outcomes cannot be
  ruled out. HOK-3702 tests that on newer PRs.
- The threshold belongs to this model on this scoring path. A retrain, or serving one seed, needs
  a new one.
- HOK-2824's separate July 2026 readout was not repeated. It concerned the frontier reader's
  knowledge cutoff.

## Cost

14.63 USD by the list-price ledger, of a 25 USD cap. No frontier calls. The run paused once, when
the Tinker balance ran out, and resumed from saved scores.
