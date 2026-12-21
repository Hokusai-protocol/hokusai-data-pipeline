# First expanded Rework Risk training run

Train three candidates from the same free-tier Inkling 2 Mini base model used for
the current ensemble. Reuse the legacy sampled training and validation rows and
their weights. Add eligible PRs from the first wave of newly scanned public
repos with April–July 2026 merges and `cr-0.2.0` outcomes at the October 1 cutoff.
Use every eligible reworked PR and the existing deterministic negative sampling
and weighting. Keep the queue's original repo assignments and exclusions.

The earliest launch is after verification shows at least 281 eligible training
repos. Select one candidate using validation loss on the same August PRs
from training repos, before opening held-out comparisons. Those PRs fall
outside all three candidates' training window. The primary promotion comparison is the selected candidate versus
the current live ensemble, paired on the same held-out examples. Report
repo-macro top-decile capture, requiring at least ten positives per repo, and its
paired 95% bootstrap interval. Report the old and new holdouts separately as
well as together, plus Brier score. Compare a single seed against a comparable
incumbent seed and report the ensemble comparison separately.

Recommend promotion only when the paired interval's lower bound is above zero,
calibration holds, and a mature evaluation on newer PRs agrees. The training
job keeps the weights for evaluation and the existing model stays deployed
until a promotion decision. This run uses the free training model. Paid
evaluation needs a separately approved cap.

Tracking [HOK-3723](https://linear.app/hokusai/issue/HOK-3723) and the continuous
training work in [HOK-3724](https://linear.app/hokusai/issue/HOK-3724).

## Scan server

The one-off snapshot builder is `rework-snapshot-build.service`. The one-off
`rework-first-training.service` waits for the verified snapshot and uses the
scope-limited Tinker secret grant on the scan role. The launcher writes
preparation and training progress to a private directory under
`/data/rework-training/runs`. A restart against that same
path reuses its preparation cache and the trainer's checkpoints. The later
dispatcher still needs an evaluation receipt and ongoing snapshot publishing.
