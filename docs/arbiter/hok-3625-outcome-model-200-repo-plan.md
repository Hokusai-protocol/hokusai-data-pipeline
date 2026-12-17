# Does the outcome-trained text model keep improving at 176 repos? The plan (HOK-3625)

Written 2026-12-11, before any training run read the corpus. Changes go in the change log at
the end. This is a development experiment. It produces no public claim.

**Questions.** HOK-3555 fine-tuned Inkling 2 Mini to predict the `cr-0.2.0` outcome (reverted
or explicitly repaired within 30 days) from what was known at merge time. Its top-decile capture
rose about 4.2 points each time the training repos doubled (95% interval 2.9 to 5.6), from 3 to
13 repos. This plan trains the same model on the HOK-3612 corpus.

1. Does capture still rise from 25% to 100% of 176 training repos?
2. How far is the model at 100% from the frontier reader, on the same PRs?
3. Does training on outcomes cause the gain, or could the untrained model already do it?
4. Does the result hold on PRs merged after the model was released?
5. Does adding HOK-3555's deep-history data (the pooled model) do better than the 176 repos
   alone? This is also the model that is kept and retrained as data arrives.

## Limits to know first

1. **Fewer positives, spread more thinly.** The corpus covers 4 months of 176 repos. It has
   5,000 positives in all, fewer than HOK-3555's 13-repo run had (about 7,749). The median repo
   has 12 positives, and 11 have none. This run tests more repos with fewer positives per
   repo. A flat curve could mean too few positives, not that more repos do not help.
2. **The held-out repos are an imprecise test.** 19 repos have usable rows, and only 13 have
   the 10 positives the capture metric needs. The standard error of the 100%-minus-25% gain
   is about 3.2 points (see "What gain can the rows detect?"), against about 2 in HOK-3555.
3. **The model may have seen the outcomes.** Inkling 2 Mini was released on 2026-11-20 with no
   published training cutoff. Every training and held-out-repo row merged before
   2026-08-01. The model may recall some outcomes, at every data size. The new-PR set (below)
   is the test that rules this out, and claims against the frontier reader rest on it.
4. **Smaller sizes also get fewer training steps.** Each example is trained on at most once,
   so 25% of the data means about a quarter of the steps. A rising curve can partly reflect
   that, as in HOK-3555.
5. **Long PRs are still cut,** less than before. A prompt holds at most 16,000 tokens. On
   HOK-3555's rows that cuts 7.9% of prompts, against 42% at 4,000. The frontier reader reads up
   to 40,000 characters of diff, so very long PRs still give it more to read.
6. **Absolute numbers do not carry over from HOK-3555.** The evaluation repos and PRs are
   different. What carries over is the slope per doubling and the gap to the frontier reader on
   the same rows.

## Data

The pinned HOK-3612 snapshot `hok-3612-315f4f0c922f`. Labels are `cr-0.2.0` at 30 days, as of
2026-10-01, for PRs merged from 2026-04-01 to 2026-08-01. The leakage validator passed on it.

| | Training repos | Held-out repos |
| --- | --- | --- |
| Repos | 176 | 20, of which 19 have usable rows |
| Rows, all | 241,869 | 24,501 |
| Positives | 5,000 | 737 |
| Rows sampled | ~10,900 (all positives, 2.5% of negatives) | ~3,110 (all positives, 10% of negatives) |

- **Which rows.** Rows the snapshot already admits: primary rows, no dependency bots, required
  text and diff present, label resolved. Every positive is kept, with a hashed share of the
  negatives. Weights make the sampled negatives stand for all of their repo's negatives, as in
  HOK-3555 and `rework-risk/0.2.0`.
- **Why 2.5% for training.** It matches HOK-3555, so the two curves can be compared. Training on
  every negative would spend about 95% of the compute on near-duplicate negatives.
- **Why 10% for held-out repos.** At 2.5% a small held-out repo keeps about 15 negatives, and the
  top-decile cut is noisy. 10% lowers the standard error of the gain from about 4.8 to 3.2
  points. Every reader is scored on the same sampled rows.
- **The 20 held-out repos** were chosen by hash and sealed in HOK-3612 before training read the
  corpus. Their identities stay in the private snapshot. Code reads them as a path and reports
  counts only.
- **Text.** The prompt is rebuilt as of the merge by `jev_state`, with the content of
  `llm-snap/0.1.0`, from the local HOK-3612 corpus. Nothing recorded after the merge is used.
- **The 16,000-token cap** covers the whole prompt. The text is cut from its end, which is the
  diff, and a line says so. The question always stays whole.
- **Order.** Row order never follows the sampling order.

## The pooled model

The model that is kept. It trains on every source of outcome-labelled public PR text so far
(owner's decision, 2026-12-11).

| Source | Repos | Positives |
| --- | --- | --- |
| HOK-3612 training repos | 176 | 5,000 |
| HOK-3028 development corpus, 2024-07 to 2026-08 | 12 | 5,961 |
| HOK-3028 spent sealed slice, training only (owner's decision, 2026-12-03) | 6 | about 4,008 |

- **Duplicates.** 5 of the 12 development repos are also HOK-3612 training repos. A PR that
  appears in both is kept once, with the HOK-3612 row. Rows are matched on repo and PR number.
- **Held-out repos stay clean.** None of the 12 development repos is a HOK-3612 held-out repo, and
  HOK-3612 verified that its held-out repos are disjoint from the sealed slice. The slice file is
  read by code as a path, and only counts are reported.
- **Sampling, settings and validation** are the same as the main curve: every positive, a hashed
  2.5% of negatives, weights back to each repo's population. About 27,000 rows.
- **Runs.** One size (all of it), seeds 0, 1 and 2.
- **Comparison.** Pooled minus the 176-repo model at 100%, paired on the same rows and averaged
  over seeds. The pooled model adds few repos but more than doubles the positives. If it beats the
  176-repo model clearly, positives matter more than repo count. That decides where more data
  should come from (see "What to collect next" in the result).

## The new-PR set

PRs merged after Inkling 2 Mini's release, so its training cannot contain their outcomes.

- **Rows.** PRs from all 200 repos merged from 2026-11-20 to 2026-12-20, with the same
  eligibility rules. Labels are `cr-0.2.0` at 30 days, read on or after 2027-01-20, when every
  window has closed. Training repos count: these PRs merged months after their training rows.
- **Sampling.** Every positive and a hashed share of the negatives. The share is fixed from row
  counts alone, before any score is read, so that the expected frontier reader spend fits within
  the cap left after the held-out repos.
- **Collected by** the HOK-3612 monthly runner. Collection does not block training.
- **Metric.** As for held-out repos. A repo counts if it has at least 10 positives. Pooled capture
  over all rows is reported beside it.

## Data sizes and seeds

- **Validation.** The first training repo, in the seed's hash order, with 100 to 1,000 positives
  decides when to stop. It is not trained on, and all three sizes share it.
- **Sizes.** 25%, 50% and 100% of the remaining 175 repos: 43, 87 and 175 repos. They are
  prefixes of the same order, so 25% is inside 50%. 25% to 100% is 2.0 doublings.
- **Seeds.** 0, 1 and 2. A seed sets the start of the LoRA weights, the row order and the repo
  order. The spread over seeds therefore covers training noise and the choice of repos.
- **About** 2,700, 5,400 and 10,500 rows a run at 25%, 50% and 100%.
- **Optional second arm.** The same 9 runs with 10% of training negatives (about 28,700 rows at
  100%), run only after the primary arm finishes and only if the free tier has room. It never
  changes the primary outcome.

## Model and training

The settings are HOK-3555's, apart from the prompt cap.

| Choice | Value |
| --- | --- |
| Model | `thinkingmachines/Inkling-2-Mini:peft:65536:free`. Open weights, 26B parameters with 5.4B active. No published knowledge cutoff |
| Method | LoRA, rank 32, AdamW, batches of 32, learning rate 2e-4 falling linearly to 0 |
| Loss | Cross-entropy on the yes/no answer token only |
| Most steps | One pass: no example is trained on more than once |
| Stopping | Validation loss is measured at 4 even points. Training stops after 2 checks in a row without a better loss, and the checkpoint with the best loss is scored |
| Validation rows | Up to 256 |
| Prompt cap | 16,000 tokens (HOK-3555: 4,000) |

There is no tuning on evaluation rows, and no run is chosen by its result. If training loss
diverges in the smoke run, the learning rate is halved once, and the change log says so.

## Comparisons on the same rows

| Reader | Source | Cost |
| --- | --- | --- |
| Trained model, 9 runs | This plan | Free tier |
| Untrained Inkling 2 Mini, same question and cap | One scoring pass | Free tier |
| Classical model | `rework_risk_v2_arm` feature model, refitted on all rows of the 176 training repos | None |
| Frontier reader | HOK-3027 arm, `claude-opus-5-5`, stated probability | Paid, Batches API |
| `rework-risk/0.2.0` | The frozen model in the owner's private folder, on the classical logit and the same frontier reading | No extra request |

The frontier reader and `rework-risk/0.2.0` share one paid reading per PR. HOK-3555's second
reading of the base model (the `llm-snap/0.1.0` prompt) is dropped: only 0.25% of its answers
gave a usable risk.

**Stack (secondary).** The 0.2.0 stacker with the trained model's log-odds as a third input, at
100%, fitted leave-one-repo-out across the evaluation repos. It says whether the trained model
adds to the frontier reading.

## Metric

- **Capture.** Macro top-decile capture at 30 days, as in the gate. Each row is weighted back to
  its repo's population, and a repo counts if it has at least 10 positives in the sample. A
  size's capture is the mean over its 3 seeds, which are also reported one by one.
- **Intervals.** The gate's two-stage bootstrap: repos, then PRs within each repo. 10,000
  resamples, seed 0. Intervals from resampling repos only are shown beside them.
- **G** is capture at 100% minus capture at 25%, paired on the same rows. **Gain per doubling**
  is G divided by 2.0.
- **Gap to the frontier reader** is the frontier reader's capture minus the 100% model's.
- **Brier score and ECE** of every reader, weighted to the population. A trained model's yes
  probability is used as it comes, without recalibration.

## What gain can the rows detect?

The trained models do not exist yet, so the standard error of G was estimated with the classical
model, which is free. It was fitted on 25% and on 100% of the training repos, in hash order, and
its G was bootstrapped on the held-out repos with 1,000 resamples. The check also printed the
classical model's own capture and G. They concern the classical model only and set no rule here.

| Held-out negatives sampled | Rows in the 13 counted repos | Standard error of G |
| --- | --- | --- |
| All | 20,366 | 2.6 points |
| **10% (chosen)** | 2,709 | **3.2 points** |
| 2.5% | 1,241 | 4.8 points |

If HOK-3555's trend holds, G should be about 8.3 points (4.2 per doubling × 2.0). With a standard
error of 3.2 points and a normal approximation:

| True gain | Called RISING | Called FLAT, proposed rule | Called FLAT, issue's rule |
| --- | --- | --- | --- |
| 0 | 2% | 34% | 62% |
| 3 points | 15% | 9% | 27% |
| 5 points | 34% | 2% | 11% |
| 8 points | 70% | 0% | 1% |
| 10 points | 88% | 0% | 0% |

So a gain on HOK-3555's trend is likely, but not certain, to show as RISING. A smaller real gain
will often read UNCLEAR. The new-PR set covers many more repos and should be more precise.

## Outcomes

The result leads with G and its interval, and with the gap to the frontier reader and its
interval. RISING, FLAT and UNCLEAR describe this model and this data only. No outcome decides by
itself whether work on a trained Rework Risk model continues (owner's decision, 2026-12-03).

| Outcome | Rule |
| --- | --- |
| RISING | G is at least 3 points, its 95% interval is above 0, and capture at 100% is above capture at 50% |
| FLAT, issue's rule | G is under 1 point, or the interval's upper bound is under 3 points |
| FLAT, proposed rule | The interval's upper bound is under 5 points |
| UNCLEAR | Anything else. The result then states what sample would decide it |

- **Floor.** FLAT if capture at 100% is not above the classical model's.
- **Consistent with HOK-3555.** The gain per doubling is reported against HOK-3555's 4.2 points
  (2.9 to 5.6). The two are called consistent if the 95% interval of the difference includes 0.
- **Credited to outcome training.** Yes if the 100% model minus the untrained model has an
  interval above 0. Otherwise a RISING outcome is reported as unattributed.
- **Reaches the frontier reader.** Yes if the gap's interval has an upper bound under 3 points.
  **Behind** if its lower bound is above 0. Otherwise unclear. This is judged on the new-PR set.
  On held-out repos it is reported, but it is not the claim, because of limit 3.
- **Adds to the frontier reader.** Yes if the stack minus the frontier reading has an interval
  above 0.

The held-out-repo result is written as soon as it exists. The new-PR result follows in
late January 2027, with the same models and rules.

## Runs, time and cost

Tokens in millions, from HOK-3555's measured 2,930 training tokens per PR at the 4,000 cap,
scaled by the mean capped prompt (2,622 tokens at 4,000, 5,424 at 16,000).

| Order | Stage | Runs | Training | Scoring |
| --- | --- | --- | --- | --- |
| 1 | Smoke run: 100%, seed 0, first 50 steps | (part of run 3) | — | — |
| 2 | Untrained model on held-out repos | 1 | 0 | ~17 |
| 3 | Seed 0: every size | 3 | ~116 | ~51 |
| 4 | Seed 1 | 3 | ~116 | ~51 |
| 5 | Seed 2 | 3 | ~116 | ~51 |
| | **Primary, held-out repos** | **10** | **~350** | **~170** |
| 6 | Pooled model, seeds 0 to 2 | 3 | ~490 | ~51 |
| | **Primary and pooled** | **13** | **~840** | **~220** |
| 7 | New-PR set, all 13 models (late January) | — | 0 | ~200 to 450 |
| 8 | Optional second arm | 9 | ~920 | ~150 |

- **Time.** HOK-3555 measured about 189M tokens a day on the free tier. The primary arm then
  takes about 2.8 days, and the pooled runs about 2.9 more: about 5.7 days in all, or about 4.4
  if scoring has its own allowance. Never project from the
  first hour: the tier allows a burst of about 177M tokens and then throttles.
- **Tinker cost.** 0 USD. Only the free model ID runs. The server's own name for the model is
  checked before any text is sent.
- **Frontier reader cost.** Hard cap of 250 USD for the whole issue (owner's decision,
  2026-12-11). Every reading goes through the Batches API. Each request's price is written to a
  ledger before it is sent, and a request that would pass the cap is refused. Expected: about
  55 USD for the held-out repos (737 positives at 0.025 USD and about 2,380 negatives at 0.016
  USD) and about 100 USD for the new-PR set.

## Keeping the weights

The new-PR test runs about six weeks after training. Tinker checkpoints expire after 7 days, and
HOK-3555's code deleted them after each run. Here:

- The pooled model's weights are the ones carried forward. When more labelled data exists, the
  next model retrains from the base model on all of it. It does not continue from these weights,
  so each model's data stays known.
- Each trained run's best weights are kept twice. On Tinker, its best sampler has its 7-day
  expiry removed; this is what scores the new-PR set. As a backup, the same weights are exported
  and downloaded, then copied to the owner's machine under `~/.hokusai-private/hok-3625/`.
- A run finishes only when the download's checksums are recorded, its safetensors headers parse,
  and the kept sampler scores 10 held-out rows again within 0.05 log-odds of its first scores.
  Otherwise the run stops for a person.
- Only checkpoints that are not a run's best are deleted.
- The weights never go to git or S3.

## Where it runs, and data handling

- `prepare` and `bundle` run on the owner's machine. The bundle is one folder with token ids,
  labels, weights and one Python file. Repos and PRs appear only as salted hashes, and the salt
  stays on the owner's machine. Token ids can be turned back into the redacted PR text, so the
  bundle is as private as that text.
- `train` runs from the bundle on a temporary AWS server (owner's decision, 2026-12-11), set up as
  in HOK-3555: outside Terraform, reached by SSH, with no S3 use for PR text. It resumes after a
  restart, retries transient errors, and stops on billing, model, cap and unknown errors. The
  server, its security group, IAM role and instance profile are deleted once results and weights
  are copied back.
- Redacted public-repo text goes only to Thinking Machines and, for the frontier reader,
  Anthropic.
- Raw PR titles, bodies and diffs never go to git, S3 or Linear. The HOK-3028 sealed slice file
  is never read, and the list of development repos is never printed.

## Work before training

1. `prepare` reads the snapshot, and for the pooled model also the HOK-3028 development rows and
   the slice, removes duplicates, applies the sampling above, and builds text with the
   16,000-token cap.
2. Folds give way to one held-out set: training repos and held-out repos, with no cross-fitting
   of the trained model.
3. `outcome_remote.py` keeps and downloads each run's best checkpoint.
4. `evaluate` applies the frozen `rework-risk/0.2.0`, refits the classical model, counts repos
   with at least 10 positives, and fits the secondary stack leave-one-repo-out.
5. The frontier reader runs through `llm_batch` under one ledger shared by both evaluation sets.
6. Unit tests for the sampling, the split, the cap and the weight check, then a smoke run.

## Change log

- **2026-12-11, before any training.** The owner chose HOK-3555's sampling (2.5% of training
  negatives), 3 sizes × 3 seeds, the free tier, a 16,000-token prompt cap, a temporary AWS
  server, and a 250 USD cap on frontier reader spend.
- **2026-12-11, while writing this plan.** Held-out negatives are sampled at 10%, not 2.5%,
  because the classical-model check above put the standard error of G at 4.8 points at 2.5%.
  No trained or frontier score exists yet. The issue's time estimate of about 2 days becomes
  about 2.8, because of the larger held-out sample.
- **2026-12-11, the pooled model was added, before any training.** HOK-3555's checkpoints were
  deleted after scoring, as designed, so nothing trained carries over. Its data does. The owner
  chose to add 3 pooled runs on all sources. The 176-repo curve stays the main test.
- **2026-12-11, while writing the code, before any training.** The sizes are 43, 87 and 175
  repos (a quarter and a half, rounded down), not 44 and 88. The 10-row check of kept weights
  uses the kept Tinker sampler, which is what will score the new-PR set. Uploading the
  download back to Tinker is a separate path that this run does not use; the download is
  checked by checksum and by reading its safetensors headers. Rows that the snapshot marks as bots are removed, as in HOK-3555. The
  pooled model shares each seed's validation repo with the main curve, and trains on none of
  that repo's rows from any source.
- **2026-12-11, `prepare` on the real data, before any training.** Every sampled row has a
  merge-time state (18,618 reused from HOK-3555). The leakage validator passed 28 feature
  columns. One of the 176 training repos has no positive and drew no negative, so the sample
  has 175 training repos; after the validation repo, the sizes are 43, 87 and 174 repos. The
  held-out sample has 3,048 rows and 737 positives in 19 repos, 13 of them counted. The pooled
  model trains on 187 repos and about 14,500 positives; deduplication removed 237 development
  positives already in the snapshot.
- **2026-12-11, frontier reading of the held-out rows, before any training.** All 3,048 sampled
  held-out rows were answered through the Batches API for 70.77 USD, 29% above the 55 USD
  estimate. 179.23 USD of the cap is left for the new-PR set. At this price per row, the new-PR
  set's negative share must be fixed so that its expected spend stays under that.
- **2026-12-16, held-out result.** Scored once; see [the result](hok-3625-held-out-result.md). RISING under both rules; pooled model level with the frontier reader (UNCLEAR by the gap rule); stack adds nothing.
