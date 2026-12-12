# Rework Risk on open PRs: rollout criteria (HOK-2824)

**Status: approved and frozen, 2026-12-12, before any open-state score was compared with an outcome.**

The live route (HOK-3643) scores an open PR at its current head. `rework-risk/0.2.0` was
fitted on rows computed at merge. This document fixes, in advance, how open-state scoring
is measured and what result allows external flags. The evaluation records this file's
SHA-256, so a later edit is visible.

## Data

- **Rows.** The HOK-3612 snapshot `hok-3612-315f4f0c922f`, held-out view: 19 repos,
  24,501 primary PRs merged 2026-04-01 to 2026-08-01, dependency and other bots removed.
  Labels are `cr-0.2.0` at 30 days, as of 2026-10-01. None of these repos trained 0.2.0.
- **Sample.** Every positive and a hashed 10% of negatives (3,048 rows, 737 positives),
  weighted back to each repo's population. This is HOK-3625's held-out sample, so its paid
  merge-time readings cover every row.
- **Held-out use.** These repos are HOK-3625's held-out set. They are used here to
  measure only: the threshold stays at 0.2.0's 0.050781568374541806 and nothing is fitted or
  tuned on them.
- **Feature-only check.** The feature model (0.2.0's fallback without a reading) is also
  scored on all 24,501 rows, for a larger sample of how the open state moves features.

## Score points

The live route's open-PR treatment, replayed on each merged PR
(`src/arbiter/rework_open_replay.py`):

| Point | `as_of` | Role |
| --- | --- | --- |
| `final_head` | When the final head was committed (GitHub), clamped to after creation and before merge | **Primary.** The last rescore before merge. Later reviews, labels and text edits are hidden |
| `pre_merge` | One second before the merge | Best case: everything but the merge |
| `merge` | The SDK's merge-time row | Reference: what 0.2.0 was fitted on |

Open treatment: one member commit, not batched, no landing message, history counted from
the default branch as it stood at `as_of`. The diff is the merge diff, which for a squash
merge is the final head's net change.

**Reading.** All points reuse the PR's merge-time reading. The re-read check below
measures what that costs.

## Metrics

All weighted to the population, for the full model (features and reading) unless stated.

- **Top-decile capture.** Macro over repos with at least 10 sampled positives: the share of
  a repo's positives among its 10% highest-ranked PRs. As in the HOK-3028 gate. Chance is 10%.
- **At the threshold.** Flag rate, capture (share of positives flagged), precision.
- **Calibration.** Mean predicted over observed rate, ECE (10 equal-width bins), Brier,
  and the calibration slope.
- **Intervals.** The gate's two-stage bootstrap: repos, then PRs within each repo. 10,000
  resamples, seed 0. Paired differences resample the same rows.
- **No-score rate.** Abstentions (empty diff) and errors (evidence, diff or head time
  unavailable), each as a share of rows.
- **Re-read check.** 300 sampled rows, chosen by identity hash before anything is read,
  are read again at their `final_head` state (cap USD 15). Reported: the share whose flag
  agrees with the merge-time reading, and the change in probability. Rows whose two prompts
  are byte-identical show the reader's own noise.

## Criteria (on `final_head`)

| | Criterion | Pass |
| --- | --- | --- |
| C1 | Ranking holds | Capture at least merge-time capture minus 5 pp (paired point estimate), and its 95% lower bound above 15% |
| C2 | Flag rate | Between 5% and 20% at the 0.0508 threshold (designed for 10%) |
| C3 | Precision | At least twice the weighted base rate |
| C4 | Calibration | Mean predicted over observed between 0.67 and 1.5, and ECE at most 0.02 |
| C5 | No-score rate | Abstentions plus errors at most 2% of rows, errors at most 1% |
| C6 | Reader stability | Flag agreement on the re-read rows at least 90% |

## Decision

- **Go.** All six pass. HOK-2833's shadow pilot may show advisory flags at 0.0508.
- **Go without flags.** C1, C5 and C6 pass, and C2, C3 or C4 fails. The pilot shows the
  probability and band only. The threshold is recalibrated on non-held-out repos before
  any flag is shown.
- **No-go.** C1, C5 or C6 fails. External flags stay off. The report records what needs
  recalibration or retraining before a retry.

## Reported alongside, not decisive

- `pre_merge` and `merge` on every metric, and the feature-only model at all three points.
- **PRs merged in July 2026,** after the reader's knowledge cutoff (2026-06-30): 981 rows,
  248 positives. Earlier rows could be in the reader's training. If July capture is more
  than 10 pp below the whole cohort's, the result is marked provisional until HOK-2833's
  prospective outcomes arrive.
- Per-repo numbers stay private. Public output names repos by digest only.
