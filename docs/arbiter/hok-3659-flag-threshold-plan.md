# Flag threshold for the fine-tuned Rework Risk model: plan (HOK-3659)

**Frozen 2026-12-17, before any threshold row was scored.** The result records this file's
SHA-256.

## Why the model changed

HOK-3659 was filed to recalibrate `rework-risk/0.2.0`, whose threshold flags 23% of PRs on
held-out repos instead of 10%. It says to carry its tests to HOK-3625's model if that became
the candidate first. The owner chose that on 2026-12-17. The fine-tuned model needs no frontier
call. On held-out repos it ranks level with 0.2.0 (29.2% against 28.6% top-decile capture),
which is not evidence that it ranks better. HOK-3702 tests that.

## Model

HOK-3625's pooled model: the mean log-odds of seeds 0, 1 and 2, all scored on Tinker's paid
tier. No seed is picked, because the seeds' held-out captures are already known.

## Threshold

- **Rows.** 2,000 PRs from HOK-3612's `primary-train` view, chosen by identity hash among the
  negatives the model never trained or validated on. It trained on every positive in the view,
  so positives are left out.
- **Rule.** The threshold is the 90th percentile of their merge-time probability. Negatives are
  98% of all PRs. Positives score higher, so the expected flag rate over all PRs is slightly
  above 10%.
- **Interval.** 1,000 resamples of whole repos, seed 3659.
- **Stop.** If more than 2% of rows have no text, no threshold is set.
- **No slope or intercept is fitted.** That needs positives the model has not seen, and the
  first ones come with HOK-3702's data. The held-out slope is reported.

## Check

Once, after the threshold is written, on HOK-2824's held-out sample (3,048 rows, 737
positives), with HOK-2824's frozen criteria C1 to C6 and its measuring code. Points are
`merge` and `final_head`. `final_head` text is rebuilt with the title and body as they stood
then, and the merge diff, as HOK-2824 did. C5 uses HOK-2824's open rows. C6 scores HOK-2824's
300 re-read rows again at `final_head`, in separate requests.

- **All six pass:** the threshold is ready for advisory flags once this model is served.
- **Any fails:** flags stay off. The threshold is not changed using held-out rows.

## Known limits

- The threshold repos are ones the model trained on, though the PRs are not. Scores there may
  differ from scores on new repos. The held-out check measures this.
- The held-out capture and ECE of this model were known before this plan. Its flag rate,
  precision and slope were not.
- Every row predates the base model's release (20 November 2026), so recall of outcomes
  cannot be ruled out here. HOK-3702 tests it.
- Passing does not turn flags on: the API serves 0.2.0 and cannot call this model yet.

## Spend

Tinker paid tier only, at most 25 USD, priced at 0.15 USD per million prompt tokens and
recorded before each request. Public-repo text only. No frontier calls.
