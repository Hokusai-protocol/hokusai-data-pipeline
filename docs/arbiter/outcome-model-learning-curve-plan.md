# Does a text model trained on outcomes get better with more data? The plan (HOK-3555)

Written 2026-12-03. Made smaller on 2026-12-04, before any result was read. Changes
are in the change log at the end. This is a development-only experiment and produces
no public claim.

**Questions.** A small open-weights model is trained to predict the `cr-0.2.0`
outcome (reverted or explicitly repaired within 30 days) from what was known at
merge time.

1. Does its top-decile capture rise as it is trained on more repos?
2. Does training on outcomes cause the gain, or could the same model already do it?
3. Does data pooled from many repos beat one repo's own history? **Deferred.**

## Limits to know first

1. **The evaluation rows cannot reliably detect a 3-point gain.** A true 3-point
   gain would be called RISING about one time in three.
2. **The model may have seen the outcomes.** Inkling-2-Mini publishes no training
   cutoff and was released on 2026-11-20. Every row merged before that. It may
   recall what happened to some PRs, so its capture may be too high at every size.
   Claims against the frontier reader need PRs merged after 2026-11-20 whose 30-day
   window has closed.
3. **The issue's split by the model's cutoff (item 8) cannot be done.** There is no
   published cutoff to split on, and no row is newer than the release. No cutoff is
   invented here, so the result will say that this part is missing.
4. **Small data sizes also get fewer training steps.** Each example is trained on at
   most once, so 25% of the data means about a quarter of the steps. A rising curve
   can partly reflect that.
5. **12 repos are scored.** One of them holds about half of their positives.
6. **Long PRs are cut.** A prompt holds at most 4,000 tokens. 42% of prompts were longer
   and lose the end of their diff, so the trained models read less than the frontier
   reader did. A gap to that reader is partly this cut.
7. **Each model trains on few repos:** 3, 6 or 13. The 25% models rest on 3 repos, so which
   repos they get matters more than in the 12-fold design.

## Data

| | Scored repos | Training-only repos |
| --- | --- | --- |
| Repos | 12 | 6 |
| Rows | 12,361 | 6,257 |
| Positives | 5,931 | 4,008 |
| Source | HOK-3028 development corpus | The spent HOK-3028 sealed slice (owner's decision, 2026-12-03) |

- **Which rows.** Every positive and a hashed 2.5% of the negatives, bots excluded.
  Weights make the sampled negatives stand for all of their repo's negatives, as in
  `rework-risk/0.2.0`. Negatives are 52.0% of the scored rows.
- **The 6 slice repos are only trained on.** They are never scored, never an
  evaluation fold and never an input to the comparison models. Their rows merged no
  later than the latest development row (2026-08-01). Code reads the slice file as a
  path and reports counts only.
- **Order.** Row order never uses `rework_risk_v2_arm.sample_order`, which chose the
  negatives and would put nearly all of them first.
- **Leakage.** The validator checks the feature columns that the classical model and
  the stacks read. The text is rebuilt as of the merge by `jev_state`, with the content of
  `llm-snap/0.1.0`. Nothing recorded after merge is used.
- **The 4,000-token cap** covers the whole prompt. The text is cut from its end, which is
  the diff, and a line says so. The question always stays whole. The mean prompt falls
  from 5,598 to about 2,600 tokens. In 0.3% of rows the title, description and file list
  alone fill the cap, so no diff is left.

## Folds and data sizes

- **Folds.** 3, with 4 scored repos each, dealt in hash order of the repo identifier. A
  repo is only scored by models that never trained on it. The HOK-3028 evaluations held out
  one repo at a time, so they have no 3-fold grouping to reuse. This is the grouping of this
  plan's first version, which the existing models' numbers below use.
- **The training pool** of a fold is the other 8 scored repos and the 6 training-only
  repos: 14 repos. They are put in one hash order that also depends on the seed. The
  training-only repos get no special place in it.
- **Validation.** The first repo in that order with 100 to 1,000 positives decides
  when to stop. It is not trained on, and all three sizes share it.
- **Main curve.** 25%, 50% and 100% of the 13 repos left: 3, 6 and 13 repos. They are
  prefixes of the order, so 25% is inside 50%. From 3 to 13 repos is 2.1 doublings.
- **Seeds.** 0, 1 and 2. A seed sets the start of the LoRA weights, the row order and
  the repo order. The spread across seeds therefore covers training noise and the
  choice of repos.
- **Deferred.** The secondary curve (25% and 50% of the rows of all training repos) and a
  repo's own history. Their code stays, and their runs are not in the bundle.

| Training set, per run | Repos | Rows: mean (range) | Positives: mean (range) |
| --- | --- | --- | --- |
| 25% | 3 | 3,794 (1,159 to 5,888) | 2,444 (389 to 3,958) |
| 50% | 6 | 7,929 (4,010 to 11,159) | 4,709 (1,572 to 7,195) |
| 100% | 13 | 14,062 (10,743 to 15,882) | 7,749 (5,566 to 8,985) |

## Model and training

| Choice | Value |
| --- | --- |
| Model | `thinkingmachines/Inkling-2-Mini:peft:65536:free`. Open weights, 26B parameters with 5.4B active. No published knowledge cutoff |
| Method | LoRA, rank 32, AdamW, batches of 32, learning rate 2e-4 falling linearly to 0 |
| Loss | Cross-entropy on the yes/no answer token only |
| Most steps | One pass: no example is trained on more than once |
| Stopping | Validation loss is measured at 4 even points. Training stops after 2 checks in a row without a better loss, and the checkpoint with the best loss is scored |
| Validation rows | Up to 256 |

The settings are the same at every size. There is no tuning on the evaluation rows,
and no run is chosen by its result. If training loss diverges in the smoke run, the
learning rate is halved, once, and the change log says so.

## The untrained model (item 6)

The base model reads the 12,361 evaluation rows in two ways, before any training:

1. **Same question.** The capped yes/no prompt that the trained models answer. Trained
   minus this reading compares like with like, and is the main comparison.
2. **`llm-snap/0.1.0` prompt,** which the issue asks for, with its own truncation and thinking
   effort 0. These answers exist already. They are reused: the prompt and the row ids are
   unchanged. They count if at least 95% state a usable risk.

The issue's fallback, a logistic regression on frozen embeddings, is not possible: Tinker's
documentation shows no way to get embeddings. Trained minus base is reported at each size
for both readings, paired by repo.

## A repo's own history (item 7), deferred

- Each scored repo is cut where half of its positives have merged. Earlier rows whose
  30 days had passed by then are for training. Later rows are scored.
- **N is 50.** A repo takes part if its earlier rows hold at least 50 positives. By
  that count 10 of the 12 repos qualify.
- The latest fifth of the earlier rows decides when to stop. Model, settings and
  seeds are the same as above.
- The pooled models at 100% are compared on the same later rows. Those models may
  have trained on other repos' PRs that merged after the scored ones.
- With fewer than 8 repos the result would be descriptive only.

## Metric and comparisons

- **Capture.** Macro top-decile capture at 30 days, as in the gate, with each row
  weighted back to its repo's population. A size's capture is the mean over its 3
  seeds, which are also reported one by one.
- **Intervals.** The gate's two-stage bootstrap: repos, then PRs within each repo.
  10,000 resamples, seed 0. Intervals from resampling repos only are shown beside them.
- **Gain per doubling** of training repos: G divided by 2.1 doublings (3 to 13 repos).
- **Brier score and ECE** of the trained models, weighted to the population.
- **Existing models on the same rows.** The classical model and the `rework-risk/0.2.0`
  recipe are refitted on the 3 folds, from scored repos only. The frontier reader,
  `claude-haiku-5-5` and GLM 5.3 Flash use their cached answers.
- **Stacking.** The 0.2.0 stacker with the trained model's log-odds as a third input, at
  each size and seed.

On these folds the existing models' capture was: classical 22.2%, Haiku 28.3%,
GLM 30.6%, frontier reader 40.9%, `rework-risk/0.2.0` 40.7%.

## What gain can the rows detect?

G is capture at 100% minus capture at 25%. Its standard error is unknown until the
models exist, so it was estimated from pairs of existing readers on these rows:

| Pair | Standard error of the difference |
| --- | --- |
| Haiku and GLM | 1.9 points |
| Frontier reader and GLM | 2.4 points |
| Frontier reader and Haiku | 2.6 points |

Random scores, averaged over 3 seeds, give about 0.9 points, which is the least it
could be. Averaging seeds lowers the error and the choice of repos raises it, so
this plan assumes 1.5 to 2.5 points. The smaller design puts it nearer the upper end:
a size has 9 models instead of 36, and a 25% model sees only 3 repos. With a normal
approximation:

| True gain | Called RISING | Called FLAT, proposed rule | Called FLAT, issue's rule |
| --- | --- | --- | --- |
| 0 | 2% | 71% (52% to 92%) | 69% (66% to 75%) |
| 3 points | 32% (22% to 50%) | 17% (12% to 27%) | 16% (9% to 21%) |
| 5 points | 71% (52% to 91%) | 2% | 2% (0% to 5%) |
| 7 points | 94% (80% to 100%) | 0% | 0% (0% to 1%) |

Main figures are for a standard error of 2.0 points; ranges cover 1.5 to 2.5. The
condition that 100% beats 50% is left out, so RISING is slightly less likely.

## Outcomes

The result leads with G and its interval. The owner did not choose between two FLAT
rules, so both labels are reported.

| Outcome | Rule |
| --- | --- |
| RISING | G is at least 3 points, its 95% interval is above 0, and capture at 100% is above capture at 50% |
| FLAT, issue's rule | G is under 1 point, or the interval's upper bound is under 3 points |
| FLAT, proposed rule | The interval's upper bound is under 5 points |
| UNCLEAR | Anything else. The result then states what sample would tell |

- **Why a second FLAT rule.** At this precision G can land under 1 point while a 5-point
  gain is still possible. The proposed rule says FLAT only when the data exclude one.
- **Floor.** FLAT if capture at 100% is not above the classical model.
- **Credited to outcome training.** Yes if trained minus base at 100% has an interval
  above 0 for both readings of the base model (only the first, if the second is not
  usable). Otherwise a RISING outcome is reported as unattributed.
- **Adds to the frontier reader.** Yes if the stack at 100% minus the frontier reading
  has an interval above 0.
- **If RISING,** the result estimates how many doublings would reach the frontier
  reader, with an interval.

## Runs, time and cost

Tokens in millions. Training includes validation.

| Order | Stage | Runs | Training | Scoring |
| --- | --- | --- | --- | --- |
| 1 | Untrained model, same question | 1 | 0 | 32 |
| 2 | Seed 0: every fold and size | 9 | 244 | 97 |
| 3 | Seed 1 | 9 | 197 | 97 |
| 4 | Seed 2 | 9 | 235 | 97 |
| | **All** | **28** | **676** | **323** |

- **Time.** The free tier allowed about 212M tokens a day. At that rate everything takes at
  most 4.7 days, or 3.2 days if scoring has an allowance of its own, which is unknown.
- **Throttling is normal.** The service allows a few minutes of work and then pauses for an
  hour or more. A run saves its state every 25 steps and continues from there.
- **Cost.** 0 USD: only the free model ID runs, and no paid ID is in the code. The server's
  own name for the model is checked before any text is sent. Each request's list price is
  written to a ledger first, and a request that would pass 300 USD is refused.
- Left out: the optional larger model, which would be paid.

## Where it runs, and data handling

- `prepare` and `bundle` run on the owner's machine. The bundle is one folder with
  token ids, labels, weights and one Python file. Repos and PRs appear only as salted
  hashes; the salt stays on the owner's machine. **Token ids can be turned back into the
  redacted PR text,** so the folder is as private as that text.
- `train` runs from the bundle, here or on a server the owner approves. It resumes after a
  restart, retries transient errors, and stops on billing, model, cap and unknown errors.
- `collect` maps the returned scores back to rows, and `evaluate` writes the result.
- Redacted public-repo text goes only to Thinking Machines (owner's approval, 2026-12-03).
  Putting it on a rented server needs the owner's approval of that provider.
- Checkpoints on Tinker are deleted when a run is done, and expire after 7 days otherwise.

## Change log

- **2026-12-03, before any training.** The owner decided that no outcome of this
  experiment decides whether to stop work on a trained Rework Risk model. That
  depends on all the evidence. RISING, FLAT and UNCLEAR describe this one model and
  this data only. The result leads with the gain and its interval.
- **2026-12-03, the issue was revised and so was this plan.** 12 folds instead of 3, 6
  training-only repos, an inner validation stop, the secondary curve, the untrained
  model, own history, Brier score and ECE. The paid fallback is gone.
- **2026-12-03, the old design's training was started and stopped.** One run (fold 0, 25%,
  seed 0) trained all 40 of its steps and scored 1,664 of its 2,728 rows before the stop.
  Its files were moved aside and are not used. Only record counts, timings and token
  counts were read while writing this revision, no score.
- **2026-12-03, after the smoke run and before any result was read.** Scoring requests now
  overlap, because one at a time was about 6 times slower. Four runs train at once. What is
  trained and scored is unchanged. The hours in the table above came before both changes.
- **2026-12-04, a smaller design, before any result was read.** The free tier throttled the
  run to about 212M tokens a day, at which the 212 runs would take about 54 days. Paying
  would cost 7,300 to 8,700 USD against a 300 USD cap. The run was stopped after 6 runs (2
  base, 4 trained). With the owner's approval: 3 folds instead of 12, prompts capped at 4,000
  tokens, and the secondary curve and own history deferred. The sizes, seeds, inner validation
  stop, metrics and outcome rules for the curve stay. The 4 trained models are not used. Of the
  finished answers only those to the `llm-snap/0.1.0` prompt are.
- **2026-12-04, also before any result was read.** Trained models are scored through a sampling
  client. Credit to outcome training now needs a gain over both readings of the base model.
