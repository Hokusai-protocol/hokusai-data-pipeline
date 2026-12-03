# Does a text model trained on outcomes get better with more data? The plan (HOK-3555)

Written 2026-12-03, before any text model was trained. Later changes go in the change
log at the end, with a date. This is a development-only experiment and produces
no public claim.

**Question.** A small open-weights model is trained to predict the `cr-0.2.0`
outcome (reverted or explicitly repaired within 30 days) from what was known at
merge time. Does its top-decile capture rise as it is trained on more repos?

## Three limits to know first

1. **The evaluation rows cannot reliably detect a 3-point gain.** A true 3-point
   gain would be called RISING about one time in three. A true gain of about 4 to
   7 points is needed for an 80% chance. This plan proposes a different FLAT rule
   for that reason (see "Outcomes").
2. **The model may have seen the outcomes.** Inkling-2-Mini has no published
   training cutoff and was released on 2026-11-20. Every development PR merged
   before that. It may recall what happened to some of them, so its capture may
   be too high at every data size. Training could also teach it to use such
   memory, which would look like a gain. Any claim against the frontier reader
   needs PRs merged after 2026-11-20 whose 30-day window has closed.
3. **There are only 12 repos.** A run trains on 2, 4 or 8 of them. One repo holds
   about half of the positives, so the number of rows at one data size varies a
   lot between runs.

## Data

| | |
| --- | --- |
| Rows | 12,361: 5,931 positives and 6,430 negatives, from 12 repos |
| Negative share | 52.0% of rows |
| Merged | 2024-07-01 to 2026-08-01 |
| Source | HOK-3028 development corpus, sealed slice excluded, bots excluded |

- These are the rows with cached frontier readings. One of the 12,362 sampled
  rows is a dependency-bot PR and is left out.
- They are every positive and a hashed 2.5% of the negatives. Weights make the
  sampled negatives stand for all of their repo's negatives, as in
  `rework-risk/0.2.0`. Within a run, training weights are scaled to mean 1.
- **Order.** Row order comes from its own hash and a seeded shuffle. It never uses
  `rework_risk_v2_arm.sample_order`, which selected the negatives and would put
  nearly all of them first.
- **Leakage.** The validator passed the 28 feature columns that the classical model
  and the stacks read. The text is rebuilt as of the merge by `jev_state`.

## Input

The text is the `jev-state/0.1.0` merge-time state that the frontier reader saw
under `llm-snap/0.1.0`: title, description, file list and diff, with the same
redaction and truncation. It is written as plain text instead of JSON. Then comes
one question, answered yes or no. The reader's 14 questions are not included.

With the model's own tokenizer, a prompt has 5,668 tokens on average (median
2,968, longest 31,063). All fit the 64K context.

## Model and training

| Choice | Value | Why |
| --- | --- | --- |
| Model | `thinkingmachines/Inkling-2-Mini:peft:65536:free` | Chosen by the owner. Open weights (Apache 2.0 on Hugging Face), 26B parameters with 5.4B active, and free to train |
| Method | LoRA, rank 32, AdamW | Tinker's defaults |
| Loss | Cross-entropy on the answer token only | Tinker Cookbook's decision recipe |
| Passes | One, in batches of 32 | The same steps per example at every data size |
| Learning rate | 2e-4, falling linearly to 0 | Between the Cookbook's decision recipe (1e-4) and its starting point for this model scaled to this batch size (2.7e-4) |
| Score | Log-odds of "yes" against "no" at the answer token | One request per row |

There is no tuning on the evaluation rows, and no run is chosen by its result. If
training loss diverges in the smoke run, the learning rate is halved, once, and the
change log says so.

## Folds, data sizes and seeds

- **Folds.** 3, with 4 repos each, dealt in hash order of the repo identifier. A
  repo is scored only by models that never trained on it.
- **Data sizes.** 25%, 50% and 100% of the 8 training repos: 2, 4 and 8 repos.
  They are prefixes of one hash order, so 25% is inside 50%.
- **Seeds.** 0, 1 and 2. The seed sets the LoRA start and the row order. It also
  enters the hash that orders the repos, so each seed has its own nested subsets.
  With one fixed order, the curve could rest on whether the largest repo happened
  to be in the 2-repo subset. The spread across seeds therefore covers both
  training noise and the choice of repos.
- **Runs.** 27, one seed at a time.

| Training set, per run | Repos | Rows: mean (range) | Positives: mean (range) |
| --- | --- | --- | --- |
| 25% | 2 | 2,714 (704 to 5,752) | 1,451 (293 to 3,346) |
| 50% | 4 | 5,506 (1,391 to 7,818) | 2,932 (508 to 4,467) |
| 100% | 8 | 8,240 (5,029 to 10,060) | 3,954 (1,860 to 5,140) |

## Metric and comparisons

- **Capture.** Macro top-decile capture at 30 days, as in the gate, with each row
  weighted back to its repo's population. All 12 repos count.
- **A data size's capture** is the mean over its 3 seeds. The seeds are also
  reported one by one.
- **Intervals.** The gate's two-stage bootstrap: repos, then PRs within each repo.
  10,000 resamples, seed 0. Intervals from resampling repos only are shown beside
  them.
- **Existing models on the same rows.** The classical model (arm 2's gradient
  boosting) and the `rework-risk/0.2.0` recipe are refitted on these folds. The
  frontier reader, `claude-haiku-5-5` and GLM 5.3 Flash use their cached answers.
- **Stacking.** The 0.2.0 stacker with the trained model's log-odds as a third
  input, at each data size and seed. Its training rows use out-of-fold scores. Those
  scores come from models that saw the evaluated fold's labels, as in ordinary
  cross-fitted stacking; the stacker itself never does.

The existing models' capture on these rows, computed while testing the evaluation
code: classical 22.2%, Haiku 28.3%, GLM 30.6%, frontier reader 40.9%,
`rework-risk/0.2.0` 40.7%.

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

| Outcome | Rule |
| --- | --- |
| RISING | G is at least 3 points, its 95% interval is above 0, and capture at 100% is above capture at 50% (unchanged from the issue) |
| FLAT | The upper bound of G's interval is **under 5 points** (proposed here) |
| UNCLEAR | Anything else. The result then states what sample would tell |

- **Why change FLAT.** The issue calls the curve FLAT when G is under 1 point or the
  upper bound is under 3 points. At this precision, G can land under 1 point while a
  5-point gain is still possible. The proposed rule says FLAT only when the data
  exclude a 5-point gain. It cannot exclude a smaller one.
- **Why keep RISING.** The interval condition already demands an observed gain of
  about 3 to 5 points. A higher threshold would only miss more real gains.
- The result also gives the verdict under the issue's own rule.
- **Floor.** If capture at 100% is not above the classical model, the outcome is FLAT.
- **Adds to the frontier reader.** Reported as yes if the stack at 100% minus the
  frontier reading has an interval above 0.
- **If RISING,** the result estimates how many doublings of data would reach the
  frontier reader, with an interval. Two doublings separate 25% from 100%.

## Cost, and staying inside 300 USD

The 27 runs train on 866M tokens and score 631M.

| Model ID | Price of the full plan |
| --- | --- |
| Free | 0 USD, rate limited |
| Paid, 64K context (0.75 USD per million to train, 0.15 to score) | 744 USD |

**The plan is to use the free ID only.** Runs resume after an interruption, so a
slow free tier costs time and not money. The free tier may need a positive prepaid
balance on the Tinker account.

**If the free tier is not enough** (the smoke run projects more than 14 days, or the
tier is withdrawn), nothing is paid for until the owner says yes to the paid ID.
With that yes, all 27 runs start again on the paid ID with the diff cut to 4,000
characters per PR instead of 40,000. That is priced at 244 USD, which leaves
room for repeated steps. It changes the input at every data size, and departs from
the issue's "same truncation", so it goes in the change log first. The design keeps
its 3 folds, 3 sizes and 3 seeds.

**The cap is enforced in code.** Each request's list price is written to a ledger
before the request is sent. A request that would pass 300 USD is refused. A paid
model ID is refused without an explicit flag, and the server's own name for the
model is checked before any text is sent. The ledger counts list prices; the
invoice can be checked with `tinker billing usage`.

## Data handling

- Only redacted public-repo PR text goes out, and only to Thinking Machines (owner's
  approval, 2026-12-03).
- Text, scores, run logs and the ledger stay in `~/.hokusai-private/hok-3555/`, with
  owner-only permissions. Results in git are pooled numbers and counts.
- Checkpoints on Tinker expire: 7 days for resuming, 30 days for scoring.

## Order of work

1. This plan, committed.
2. `prepare`: build the text, run the leakage validator, count tokens. Done locally.
3. `smoke`: 256 training examples. It reports speed, throttling, loss and the
   projected time and cost. It scores no PR.
4. The owner reviews the projection and this plan's open choices.
5. `train`, then `evaluate`, then the result document.

## Change log

- **2026-12-03, before any training.** The owner decided that no outcome of this
  experiment decides whether to stop work on a trained Rework Risk model. That
  depends on all the evidence. RISING, FLAT and UNCLEAR describe this one model and
  this data only. The result leads with the gain and its interval.
