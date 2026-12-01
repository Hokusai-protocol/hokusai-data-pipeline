# Rework Risk arm 5: the outcome-trained model (HOK-3028)

Arm 5 is frozen at `rework-risk/0.1.0` and registered in `ARM_FACTORIES` as
`hok-3028-rework-risk`, variant `rework_risk`, role `arm5`.

**On development data arm 5 does not clearly beat arm 2.** It is 2.6 points
ahead on macro top-decile capture, and the 95% interval on that difference
includes zero. Tuning stopped after two model families, as the brief required.
This is the best honest version, not a version expected to clear the gate.

## Development results

Folds: each of the 12 development repos is held out in turn. Arms are fitted on
the other repos' rows whose 30-day label window closed by 2026-02-01, and scored
on the held-out repo's merges from 2026-02-01 to 2026-08-01. Target cr-0.2.0,
30-day horizon. Dependency-bot PRs are left out, as in the gate. That leaves
88,158 rows and 1,740 positives. Arms 1, 2 and 5 ran through their gate
adapters. Numbers are in `hok-3028-arm-5-dev-results.json`, produced by
`scripts/arbiter/eval_arm5_dev.py`.

Macro top-decile capture per repo (chance is 10%):

| Arm | Macro | Per-repo min / median / max | Brier | ECE |
| --- | --- | --- | --- | --- |
| Arm 5 `rework_risk` | 25.1% | 9.5% / 24.6% / 51.0% | 0.0166 | 0.0155 |
| Arm 2 `jit_gbm` | 22.5% | 4.8% / 21.2% / 45.1% | 0.0171 | 0.0185 |
| Arm 2 `jit_lr` | 22.5% | 4.8% / 23.2% / 45.1% | 0.0169 | 0.0166 |
| Arm 5's text model alone | 22.7% | 2.7% / 21.2% / 37.3% | | |
| Arm 1, lines touched | 16.9% | 0.0% / 19.0% / 27.5% | | |
| Arm 1, files touched | 16.6% | 5.4% / 17.6% / 27.3% | | |

Arm 5 minus each arm, paired bootstrap, 2,000 resamples:

| Against | Difference | 95% interval | Repos where arm 5 is higher |
| --- | --- | --- | --- |
| Arm 2 `jit_gbm` | +2.6 pp | −0.6 to +5.7 | 8 of 12 |
| Arm 2 `jit_lr` | +2.6 pp | −0.8 to +6.8 | 7 of 12 |
| Arm 1, lines touched | +8.1 pp | +3.3 to +13.2 | 11 of 12 |
| Arm 1, files touched | +8.4 pp | +2.9 to +15.1 | 10 of 12 |
| Arm 1, `trivial_lr` | +7.8 pp | +2.6 to +12.5 | 9 of 12 |

Against the gate's rules:

- **Table stakes** need the interval's lower bound above zero against every
  arm-1 and arm-2 variant. Arm 5 meets that against arm 1 and misses it against
  both arm-2 variants.
- **Arm 4 (Jev steelman)** was scored on a random development sample; 13,022 of
  its rows (261 positives) fall in the evaluation period. On those rows arm 5
  has 27.0%, arm 4 has 22.7% and arm 2 has 19.0%. Arm 5 minus arm 4 is +4.3 pp
  (−9.2 to +16.5), a ratio of 1.19. The gate needs +10 pp and 1.25. The sample
  is small, so this interval says little either way.
- **Calibration** is fine. Against arm 4 on the same rows, the upper bound of
  the Brier difference is +0.0001 (limit +0.002) and of the ECE difference
  +0.0074 (limit +0.01). Against arm 2 on all rows arm 5 is slightly better on
  both.

## Before and after the encoder's training cutoff

The frozen arm has no pretrained part. Its text input is a fixed hash of word
counts, which has no weights and was trained on nothing, so no PR can be inside
a training cutoff and there is nothing to split.

An encoder was tried and dropped (below). Its details, for the record:
`BAAI/bge-small-en-v1.5`, revision `5c38ec7c405ec4b44b94cc5a9bb96e735b38267a`,
`model.safetensors` SHA-256
`3c9f31665447c8911517620762200d2245a2518d6e7208acc78cd9db317e21ad`, weights last
changed on the Hub on 2024-02-22. The earliest development merge is 2024-07-01,
so every development row is after that date and the "before" side was empty.

## The model

Inputs are the frozen `feature.*` columns and the merge-time state built by
`jev_state.state_for_row` (title, description, file list and redacted diff,
same truncation as arms 3 and 4).

1. **Feature model.** `HistGradientBoostingClassifier` with arm 2's settings, on
   every training row.
2. **Text model.** The state is split into four texts: title and description,
   file paths with kind and status, added lines, removed lines. Each is counted
   into hashed buckets (2^18, 2^16, 2^18, 2^18; word pairs as well for the
   prose). Counts get sublinear TF-IDF fitted on the training rows, each block
   is scaled to unit length, and an L2 logistic regression (C = 0.3) is fitted.
   It reads every training positive and 5 negatives per positive from each
   repo, chosen by a seeded hash and weighted to stand for all negatives.
3. **Score and probability.** The score is the plain mean of the two models'
   log-odds. A one-input logistic regression maps it to a probability. It is
   fitted on training rows scored by models that never saw their repo (4 folds
   by repo). Nothing is fitted on evaluation rows.

A row with no state gets the text model's weighted median training score.
`frozen_sha256()` covers every setting and is pinned in the tests.

## What was tried

Selection was on macro top-decile capture over the folds above. Differences
are against arm 2 `jit_gbm` (22.5%).

| Variant | Difference | 95% interval |
| --- | --- | --- |
| **Family A, late fusion** | | |
| Hashed text, equal-weight mean (frozen) | +2.6 pp | −0.6 to +5.7 |
| Hashed text, learned two-input combiner | +2.9 pp | −1.2 to +6.8 |
| Encoder embeddings, text model alone | −5.6 to −5.9 pp | about −15 to +3.5 |
| Encoder embeddings, best fusion weight | +0.5 pp | −2.4 to +3.7 |
| Hashed text plus encoder embeddings | +3.2 pp | −0.6 to +7.2 |
| **Family B, one joint boosted model** | | |
| Features plus stacked hashed-text score | −1.4 pp | −5.8 to +3.9 |
| Features plus 16 embedding components | +2.4 pp | −2.8 to +7.7 |
| Features plus 64 embedding components | +0.0 pp | −4.6 to +4.5 |
| **Feature model changes** | | |
| Within-repo relative features | −2.5 pp | −7.8 to +2.1 |
| Smaller trees | +0.4 pp | −3.0 to +3.4 |
| Rows reweighted to balance repos | −2.6 pp | |

Every text variant lands within about 3 points of arm 2, and no interval
excludes zero. The equal-weight mean was the first fusion tried, in the cheap
check before any encoder work, and is frozen because it has the narrowest
interval and no learned weight that could move between folds. The learned
combiner's text weight ranged from 0.0 to 0.77 across folds. About 20 variants
were compared on the same folds, so the +2.6 is, if anything, optimistic.

The encoder added an estimated 0.6 points on top of hashed text, cost about
three hours of embedding for 113,000 rows on a laptop, and was dropped.

## Running it at the gate

```bash
python scripts/arbiter/run_gate.py score \
  --arms hok-3024-baselines,<arm 3>,<arm 4>,hok-3028-rework-risk,<arm 6> \
  --content-root ~/hokusai-data/arbiter-corpus ...
```

- `--content-root` is the corpus root (clones, private capture, feature rows).
- Arm 5 builds a state for each sampled training row and each evaluation row,
  at about 40 rows a second on 8 cores. Hashed counts are cached in
  `HOK3028_ARM5_CACHE` (default
  `~/.hokusai-private/hok-3028-arm5/hashed-text.sqlite`), so a stopped run
  resumes. The cache names repos and is derived from private text; it must stay
  outside git and cloud-synced folders.
- No extra packages and no network access.

## Rehearsal

`run_gate.py rehearse --until 2026-08-01 --stand-ins --arms
hok-3024-baselines,hok-3028-rework-risk --content-root <corpus>` runs with
`rework_risk` in the arm-5 role. Six development repos stand in for the slice
(44,736 primary rows, 1,204 positives) and arm 2 `jit_lr` stands in for arm 4.

The rehearsal outcome is **TABLE-STAKES FAIL**, which matches the development
folds. Arm 5 has 24.4% macro top-decile capture, `jit_gbm` 20.2% (difference
+4.2 pp, −1.1 to +7.7) and `jit_lr` 23.1% (+1.3 pp, −3.3 to +5.5). The
calibration checks pass.

## Disclosures

- Development work kept a private cache of raw merge-time states for
  development repos under `~/.hokusai-private/hok-3028-arm5/`. It never left
  the machine and is not needed by the frozen arm.
- The session that built this arm never opened the evaluation slice file. It
  did, by mistake, print a directory listing whose file names were the 12
  development repos. The names were not used; the model never reads a repo's
  identity.
