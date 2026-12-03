# Does a text model trained on outcomes get better with more data? The plan (HOK-3555)

Written 2026-12-03 and revised the same day, when the issue was revised. The
revised design has not been run. Changes are in the change log at the end. This is
a development-only experiment and produces no public claim.

**Questions.** A small open-weights model is trained to predict the `cr-0.2.0`
outcome (reverted or explicitly repaired within 30 days) from what was known at
merge time.

1. Does its top-decile capture rise as it is trained on more repos?
2. Does training on outcomes cause the gain, or could the same model already do it?
3. Does data pooled from many repos beat one repo's own history?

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
  the stacks read. The text is rebuilt as of the merge by `jev_state`, with the same
  content and truncation as `llm-snap/0.1.0`. Nothing recorded after merge is used.

## Folds and data sizes

- **Folds.** 12. Each scores one repo with models that never trained on it.
- **The training pool** of a fold is the other 11 scored repos and the 6 training-only
  repos: 17 repos. They are put in one hash order that also depends on the seed. The
  training-only repos get no special place in it.
- **Validation.** The first repo in that order with 100 to 1,000 positives decides
  when to stop. It is not trained on, and all three sizes share it.
- **Main curve.** 25%, 50% and 100% of the 16 repos left: 4, 8 and 16 repos. They are
  prefixes of the order, so 25% is inside 50%, and each size doubles the one before.
- **Secondary curve.** 25% and 50% of the rows of all 16 repos, in order of a hash of the
  PR identifier. Its 100% is the main curve's 100%.
- **Seeds.** 0, 1 and 2. A seed sets the start of the LoRA weights, the row order and
  the repo order. The spread across seeds therefore covers training noise and the
  choice of repos.

| Training set, per run | Repos | Rows: mean (range) | Positives: mean (range) |
| --- | --- | --- | --- |
| Repos, 25% | 4 | 4,952 (2,022 to 9,510) | 3,030 (642 to 6,315) |
| Repos, 50% | 8 | 10,714 (5,458 to 13,327) | 6,222 (1,960 to 8,069) |
| Repos, 100% | 16 | 17,166 (13,186 to 18,224) | 9,235 (6,544 to 9,777) |
| Rows, 25% | 16 | 4,291 (3,296 to 4,556) | 2,300 (1,633 to 2,421) |
| Rows, 50% | 16 | 8,583 (6,593 to 9,112) | 4,631 (3,277 to 4,875) |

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

The base model scores the 12,361 evaluation rows twice, before any training:

1. With the `llm-snap/0.1.0` prompt and truncation, at thinking effort 0. The answer
   schema is written into the prompt, because Tinker has no structured output.
2. With the yes/no question that the trained models answer.

**Rule, fixed now.** The first reading is the base model if at least 95% of its answers
state a usable risk. Otherwise it is the second. The issue's fallback, a logistic
regression on frozen embeddings, is not possible: Tinker's documentation shows no way
to get embeddings. The result says which reading was used. Trained minus base is
reported at each size, paired by repo.

## A repo's own history (item 7)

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
- **Gain per doubling** of training repos: half of G, because 25% to 100% is two doublings.
- **Brier score and ECE** of the trained models, weighted to the population.
- **Existing models on the same rows.** The classical model and the `rework-risk/0.2.0`
  recipe are refitted on the 12 folds, from scored repos only. The frontier reader,
  `claude-haiku-5-5` and GLM 5.3 Flash use their cached answers.
- **Stacking.** The 0.2.0 stacker with the trained model's log-odds as a third input, at
  each size and seed.

On the earlier 3 folds the existing models' capture was: classical 22.2%, Haiku 28.3%,
GLM 30.6%, frontier reader 40.9%, `rework-risk/0.2.0` 40.7%.

## What gain can the rows detect?

G is capture at 100% minus capture at 25%. Its standard error is unknown until the
models exist, so it was estimated from pairs of existing readers on these rows (with the
earlier 3-fold design; not recomputed):

| Pair | Standard error of the difference |
| --- | --- |
| Haiku and GLM | 1.9 points |
| Frontier reader and GLM | 2.4 points |
| Frontier reader and Haiku | 2.6 points |

Random scores, averaged over 3 seeds, give about 0.9 points, which is the least it
could be. Averaging seeds lowers the error and the choice of repos raises it, so
this plan assumes 1.5 to 2.5 points. With a normal approximation:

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
  above 0. Otherwise a RISING outcome is reported as unattributed.
- **Adds to the frontier reader.** Yes if the stack at 100% minus the frontier reading
  has an interval above 0.
- **Pooled against own history.** The difference is reported with its interval.
- **If RISING,** the result estimates how many doublings would reach the frontier
  reader, with an interval.

## Runs, time and cost

| Order | Stage | Runs | Most hours |
| --- | --- | --- | --- |
| 1 | Untrained model | 2 | 3 |
| 2 | Main curve, one seed at a time | 108 | 171 |
| 3 | Own history | 30 | 5 |
| 4 | Secondary curve | 72 | 74 |
| | **All** | **212** | **253** |

- The hours assume 13,000 tokens per second for training and scoring, and that no run
  stops early. The old run trained at 12,000 and the smoke run at 14,000. Scoring now
  uses the training client, whose speed has not been measured.
- **The main curve alone may pass 5 days** (about 7), and the secondary curve adds about
  3. It therefore runs last. A stop after any seed leaves whole curves for the seeds before it.
- **Running several runs at once.** Tinker's documentation gives no limit for the free
  tier. The number of workers is an option and defaults to 1.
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
