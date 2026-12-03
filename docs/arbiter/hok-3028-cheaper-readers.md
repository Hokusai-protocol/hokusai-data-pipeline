# Cheaper readers for Rework Risk v2 (HOK-3028)

A product-cost experiment. `rework-risk/0.2.0` reads each PR with a frontier
model (`claude-opus-5-5`). This asks whether a cheaper model could do the
reading. It is not a gate arm: nothing is registered, and no frozen file is
changed.

## Verdicts

The decision rule was fixed before any answer was read. A cheaper reader is
"adoptable" if its stacked macro top-decile capture on all held-out rows is
within 3 points of the frontier reader's and the lower bound of the paired 95%
interval (cheaper minus frontier) is above −8 points.

| Reader | Stacked capture | Frontier reader | Difference (95% interval) | Verdict |
| --- | --- | --- | --- | --- |
| `claude-haiku-5-5` | 25.5% | 39.4% | −13.9 pp (−20.3 to −3.5) | **Not adoptable** |
| GLM 5.3 Flash | 30.0% | 39.4% | −9.4 pp (−16.2 to −0.5) | **Not adoptable** |
| Kimi K3.1 Pro | not evaluated | | | **No verdict**: stopped at the spend cap after a 100-row pilot |
| DeepSeek V4.1 Flash 1017 (Sail, 4-bit) | 28.7% | 39.4% | −10.7 pp (−17.2 to −2.1) | **Not adoptable** |

Haiku, GLM and DeepSeek each fail both parts of the rule. Each is lower than
the frontier reader in 11 of 12 repos.

## Haiku 5.5

Model `claude-haiku-5-5`, Anthropic API, effort `medium`, the frontier arm's
instructions and answer schema unchanged. Knowledge cutoff June 2026, the same
as the frontier reader's, so "after cutoff" is the same split: merges after
2026-06-30.

Held-out rows are the 3,844 the frontier reader answered (1,728 positives, 12
repos). After the cutoff: 579 rows, 263 positives, 6 repos with enough
positives. Chance for capture is 10%.

| Macro top-decile capture | Haiku | Frontier | Haiku minus frontier |
| --- | --- | --- | --- |
| Stacked, all rows | 25.5% | 39.4% | −13.9 pp (−20.3 to −3.5) |
| Stated probability, all rows | 27.6% | 37.4% | −9.8 pp (−17.1 to −1.4) |
| Stacked, after cutoff | 33.5% | 45.3% | −11.8 pp (−24.4 to +1.0) |
| Stated probability, after cutoff | 33.7% | 47.0% | −13.3 pp (−25.4 to −1.7) |

| Calibration, all rows | Haiku | Frontier | Haiku minus frontier |
| --- | --- | --- | --- |
| Brier, stacked | 0.0165 | 0.0160 | +0.0004 (+0.0002 to +0.0007) |
| ECE, stacked | 0.0145 | 0.0096 | +0.0050 (+0.0019 to +0.0071) |
| Mean stated probability (true rate 2.0%) | 8.8% | 10.1% | |

- **Ranking.** Haiku's reading is much weaker. Its stacked capture of 25.5% is
  close to the arms that read no text on the same rows: 20.2% for arm 2
  `jit_gbm` and 23.5% for `rework-risk/0.1.0`
  (`hok-3028-arm-5-v2.md`).
- **Stacking does not help Haiku.** Its stacked score is 2.1 points below its
  own stated probability. For the frontier reader, outcome training added
  nothing measurable over the frontier model alone (+2.0 pp, −2.2 to +4.1).
- **Calibration.** Like the frontier model, Haiku states about four to five
  times the true rate. The stacker fixes that for both; Haiku's stacked
  probabilities are slightly worse.
- **Answers.** All 12,362 rows were answered. None was unparseable, refused or
  cut off.
- **Cost.** 6.24 USD for 12,362 rows: 0.0005 USD a PR through the Batches API,
  against 0.016 for the frontier reader through batches.
- **Latency.** Median 1.5 s, 90th percentile 4.1 s, over 200 rows asked one at a
  time. The other rows went through the Batches API, which has no per-request
  latency.

## GLM 5.3 Flash

Model `z-ai/glm-5.3-flash-20260826` (open weights, MIT, released 2026-08-26),
through OpenRouter pinned to one US endpoint, Wafer (`wafer/us`), with no
fallback. That endpoint serves a 4-bit (nvfp4) version, so these numbers are
for that endpoint, not the full-precision weights. Reasoning effort `high`: the
frontier arm's `medium` does not exist for this model. It was added after the
Kimi pilot, at the owner's suggestion, in place of Kimi.

Same 3,844 held-out rows (1,728 positives, 12 repos).

| Macro top-decile capture | GLM | Frontier | GLM minus frontier |
| --- | --- | --- | --- |
| Stacked, all rows | 30.0% | 39.4% | −9.4 pp (−16.2 to −0.5) |
| Stated probability, all rows | 28.6% | 37.4% | −8.8 pp (−16.1 to −1.0) |
| After cutoff | no rows | | |

| Calibration, all rows | GLM | Frontier | GLM minus frontier |
| --- | --- | --- | --- |
| Brier, stacked | 0.0164 | 0.0160 | +0.0004 (+0.0002 to +0.0006) |
| ECE, stacked | 0.0138 | 0.0096 | +0.0042 (+0.0013 to +0.0058) |
| Mean stated probability (true rate 2.0%) | 5.5% | 10.1% | |

- **Ranking.** GLM is ahead of Haiku (30.0% against 25.5% stacked) but well
  short of the frontier reader. Its stated probability alone is higher than
  the frontier reader's in none of the 12 repos.
- **After cutoff.** Z.ai states no knowledge cutoff. The owner accepted the
  release date, 2026-08-26, as a bound. The held-out window ends 2026-08-01,
  so no held-out row is after it and there is no after-cutoff figure.
- **Calibration.** GLM states 5.5%, closer to the true rate than either other
  reader, but still almost three times it. Its stacked probabilities are
  slightly worse than the frontier reader's.
- **Answers.** 12,361 of 12,362 rows were answered. One request ended with a
  provider error and no answer (0.008%). It is a stacker training row, so it
  was left out of the fit; no held-out row needed the fallback.
- **Cost.** 5.47 USD for 12,362 rows: 0.0004 USD a PR at the synchronous price,
  against 0.016 for the frontier reader through batches.
- **Latency.** Median 4.9 s, 90th percentile 8.8 s, over every row.

## Kimi K3.1 Pro: pilot only

Model `moonshotai/kimi-k3.1-pro` (open weights, released November 2026),
through OpenRouter pinned to one US endpoint, Wafer (`wafer/us`), with no
fallback. Reasoning effort `high`: the frontier arm's `medium` does not exist
for this model. Moonshot states no knowledge cutoff; the owner accepted an
unverified third-party figure of December 2025, under which every held-out row
is after the cutoff.

A 100-row pilot, 1.25 USD:

- Every request was served by Wafer and every answer parsed against the schema.
- 0.0125 USD a PR. About 90% of that is reasoning output: 1,274 output tokens a
  row, 1,148 of them reasoning.
- Median latency 44 s, 90th percentile 90 s.
- All 12,362 rows would cost at least 155 USD (the pilot was nearly all
  negatives, which cost less; see the DeepSeek section). With Haiku that passes the 100 USD
  cap, so the full run was not started and there is no quality number.

At 0.0125 USD a PR, Kimi through this route would save 20% against the frontier
reader through batches (0.016) and 60% against its list price (0.031).

## DeepSeek V4.1 Flash 1017

**Not adoptable, and no better than GLM.** All 12,362 rows ran on Sail
Research's US endpoint (`sail-research/fp4/us`, a 4-bit version, zero data
retention), chosen after the Particle AI pilot below projected over the cap.

| Macro top-decile capture, 3,844 held-out rows | DeepSeek | Frontier | DeepSeek minus frontier |
| --- | --- | --- | --- |
| Stacked | 28.7% | 39.4% | −10.7 pp (−17.2 to −2.1) |
| Stated probability | 27.3% | 37.4% | −10.1 pp (−17.6 to −3.0) |

- **Against GLM:** 28.7% against 30.0% stacked, −1.3 pp (−7.6 to +5.3). Level.
- **Cut-off answers.** 962 of 12,362 rows (7.8%) have no usable answer, 956 of
  them stopped at the 16,000-token limit. Among held-out rows that is 11.7% of
  positives and 3.2% of negatives. They got the fixed fallback.
- **The cut-offs do not explain the result.** On the 3,574 held-out rows
  DeepSeek did answer, it has 29.9%, GLM 32.3% and the frontier reader 39.9%.
  This check was added after the result was seen; it does not decide.
- **Calibration, stacked:** Brier 0.0163 and ECE 0.0116, against 0.0160 and
  0.0096. Mean stated probability 6.5% against a true rate of 1.8%.
- **Cost:** 14.94 USD. 0.0009 USD for a PR that held up and 0.0015 for a
  positive, so about twice GLM's price.
- **Latency:** median 43 s, 90th percentile 138 s, with up to 96 requests at once.
- **Memory.** The model may have seen these outcomes, and still scored low. No
  held-out row is after its cutoff bound, so there is no after-cutoff figure.

### Particle AI pilot

The 100-row pilot cost **$0.4207**, or **$0.00421 per PR**. All 100 answers
parsed, with zero unparseable or cut-off responses. Median latency was
16.61 s and the 90th percentile was 46.34 s. Output averaged 4,429 tokens
per request, including 4,265 reasoning tokens. Every response reported
Particle AI as the provider.

**The pilot was not a random part of the sample.** It took rows in the hash
order that also selects the negatives, so negatives came first: 97 of the 100
were PRs that held up, against 52% of the full sample. Three positives are too
few to measure ranking. The $0.00421 is close to the price of an ordinary PR,
but it understates the sample, where positives cost more.

The harness projected **$52.04** for all 12,362 rows. Corrected for the mix
(positives cost 1.39 times a negative for GLM), it is about **$61**. Either
figure exceeds both the $15 threshold for automatic continuation and the $20
model cap. The experiment on this endpoint stopped after the pilot, so there is
no quality number for it.

DeepSeek released the MIT-licensed 763B-parameter checkpoint on October 17,
2026. The model card links the original V4.1 Flash technical report. Its
pre-training section describes adding recent open-source repositories and
commits. DeepSeek gives no overall training cutoff for the 1017 checkpoint.
The evaluation uses October 17 as a conservative upper bound. A third-party
financial-knowledge benchmark estimates June 2026 for reliable knowledge and
detects some knowledge into August. That estimate does not date the training
code. [Release](https://api-docs.deepseek.com/news/news261017/) ·
[Model card](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017) ·
[Technical report](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash/blob/main/DeepSeek_V41_Tech_Report.pdf) ·
[FinCutBench](https://arxiv.org/abs/2611.11588)

**Memory check.** DeepSeek may have seen these PRs and their outcomes. There
are no after-cutoff rows under the conservative bound. A good score cannot
be trusted without a second test on PRs merged after October 17, with full
30-day outcome follow-up. That test would need a fresh holdout, merge-time
inputs, the same sampling and weighting rules, frozen scoring settings, and
paired frontier scores.

**Pilot route.** Particle AI US standard (`particle-ai/us`) advertises structured
outputs, `response_format`, `max_tokens`, and reasoning controls. Its standard
synchronous policy provides zero data retention and requires opt-in before
using content for training. No endpoint in the snapshot advertises FP16,
BF16, or FP32. OpenRouter lists Particle's weight precision as unknown,
so this route cannot establish full-precision performance. The request pins
that endpoint, disables fallback, requires supported parameters, and requests
ZDR and denied data collection. The reader sends `high`, the native effort
DeepSeek maps the frontier's `medium` to. The standard route costs $0.05 input,
$0.90 output, and $0.003 cached input per million tokens at the snapshot.
[Particle terms](https://particle.ai/terms/) ·
[DeepSeek effort mapping](https://api-docs.deepseek.com/guides/thinking_mode/) ·
[OpenRouter routing](https://openrouter.ai/docs/guides/routing/provider-selection)

**Hosted tuning.** Fireworks lists LoRA fine-tuning and deployment for this
checkpoint. Its Serverless Training API lists $0.60 prefill, $0.12 cached
prefill, $3.60 sampled, and $4.98 trained per million tokens at 256K context.
Fireworks lists base serverless inference at $0.30 input / $0.006 cached
input / $1.20 output per million tokens. It publishes no separate serverless
adapter rate for this checkpoint. Dedicated adapter serving is billed by
GPU-second at the chosen deployment's GPU rates (from $8 per GPU-hour). Other public offerings
reviewed did not establish checkpoint-specific tuning or adapter prices.
[Fireworks model support](https://fireworks.ai/models/deepseek-ai/deepseek-v4p1-flash-1017) ·
[Fireworks pricing](https://fireworks.ai/pricing)

### OpenRouter provider snapshot

December 3, 2026. The snapshot covers 56 endpoints across 43 providers.
Prices are USD per million tokens for input, output, and
cached input. ZDR and safety-retention eligibility come from the OpenRouter
endpoint registry. For routes outside that registry, the table uses OpenRouter's
provider-level retention label where available. The training column is also
provider-level. An endpoint's ZDR designation can be more restrictive than
the provider's general policy. Provider names link to the registered privacy
policies. OpenRouter's own policy covers handling at the router.
[OpenRouter privacy policy](https://openrouter.ai/privacy/) · [Model endpoints](https://openrouter.ai/api/v1/models/deepseek/deepseek-v4.1-flash-1017/endpoints) ·
[ZDR endpoints](https://openrouter.ai/api/v1/endpoints/zdr) ·
[Provider registry](https://openrouter.ai/providers)

| Provider | Endpoint | Quantization | Input / output / cached | Data retention | Trains |
| --- | --- | --- | --- | --- | --- |
| [Sail Research](https://www.sailresearch.com/privacy) | `sail-research/fp4/us` | fp4 | 0.02 / 0.2 / 0.001 | ZDR | No |
| [Sail Research](https://www.sailresearch.com/privacy) | `sail-research/fp4` | fp4 | 0.02 / 0.2 / 0.001 | ZDR | No |
| [Wafer](https://www.wafer.ai/privacy-policy) | `wafer/us` | mxfp4 | 0.036 / 0.5 / 0.01 | ZDR | No |
| [Particle AI](https://particle.ai/privacy/) | `particle-ai/us/flex` | unknown | 0.04 / 0.75 / 0.003 | ZDR | No |
| Ambient | `ambient/fp4` | fp4 | 0.045 / 0.25 / 0.0025 | Retains prompts | No |
| [Particle AI](https://particle.ai/privacy/) | `particle-ai/us` | unknown | 0.05 / 0.9 / 0.003 | ZDR | No |
| [Tenstorrent](https://tenstorrent.com/privacy) | `tenstorrent/fp8` | fp8 | 0.054 / 0.3 / 0.0024 | ZDR | No |
| [Morph](https://morphllm.com/privacy) | `morph/fp8` | fp8 | 0.059 / 0.52 / 0.005 | ZDR | No |
| [Pearl Research](https://pearlresearch.ai/legal/privacy) | `pearl-research/fp4` | fp4 | 0.06 / 0.3 / 0.003 | ZDR | No |
| [Wafer](https://www.wafer.ai/privacy-policy) | `wafer/mxfp4` | mxfp4 | 0.066 / 0.5 / 0.0065 | ZDR | No |
| [Pareto Inference](https://paretoinference.com/privacy) | `pareto-inference/fp8` | fp8 | 0.075 / 0.3 / 0.0015 | ZDR | No |
| [Cloudflare](https://developers.cloudflare.com/workers-ai/privacy) | `cloudflare` | unknown | 0.075 / 0.3 / 0.003 | ZDR | No |
| [DeepInfra](https://deepinfra.com/privacy) | `deepinfra/fp8/flex` | fp8 | 0.0784 / 0.2352 / 0.002352 | ZDR | No |
| [InferenceNet](https://inference.net/privacy-policy) | `inference-net/us` | fp8 | 0.08 / 0.635 / 0.008 | ZDR | No |
| [InferenceNet](https://inference.net/privacy-policy) | `inference-net/fp8` | fp8 | 0.08 / 0.635 / 0.008 | ZDR | No |
| [StreamLake](https://www.streamlake.ai/document/DOC/mgkci47q13qr66h9i54) | `streamlake/fp8` | fp8 | 0.09 / 0.36 / 0.0018 | Retains prompts | No |
| [DeepInfra](https://deepinfra.com/privacy) | `deepinfra/fp8` | fp8 | 0.098 / 0.294 / 0.00294 | ZDR | No |
| [ModelRun](https://www.modular.com/legal/privacy) | `modelrun/fp4` | fp4 | 0.1 / 0.5 / 0.003 | ZDR | Unverified |
| [Reka](https://reka.ai/legal/privacy-policy) | `reka` | unknown | 0.1 / 0.5 / 0.003 | ZDR | Unverified |
| [Cohere](https://cohere.com/privacy) | `cohere/fp8` | fp8 | 0.115 / 0.4 / 0.0025 | ZDR | No |
| [River](https://river.ai/privacy-policy) | `river` | unknown | 0.12 / 0.48 / 0.0024 | ZDR | No |
| [Relace](https://relace.ai/legal/privacy-policy) | `relace/fp4` | fp4 | 0.12 / 0.5 / 0.003 | ZDR | No |
| [Baidu](https://intl.cloud.baidu.com/en/doc/Agreements/s/Plr0fi68q-intl-en) | `baidu/fp8` | fp8 | 0.1498 / 0.60455 / 0.00321 | Unverified | Unverified |
| [Fireworks](https://fireworks.ai/privacy-policy) | `fireworks/flex` | unknown | 0.15 / 0.6 / 0.003 | ZDR | No |
| [Doubleword](https://doubleword.ai/privacy) | `doubleword/fp8` | fp8 | 0.15 / 0.6 / 0.003 | ZDR | No |
| [Fireworks](https://fireworks.ai/privacy-policy) | `fireworks/spot` | unknown | 0.15 / 0.6 / 0.003 | ZDR | No |
| [SiliconFlow](https://docs.siliconflow.com/en/legals/privacy-policy) | `siliconflow/fp8` | fp8 | 0.15 / 0.6 / 0.003 | Retains prompts | No |
| [DeepSeek](https://chat.deepseek.com/downloads/DeepSeek%20Privacy%20Policy.html) | `deepseek` | unknown | 0.15 / 0.6 / 0.003 | Retains prompts | Yes |
| Makora | `makora/fp8` | fp8 | 0.15 / 0.8 / 0.006 | ZDR | No |
| [Alibaba](https://www.alibabacloud.com/help/en/legal/latest/alibaba-cloud-international-website-privacy-policy) | `alibaba` | unknown | 0.18 / 0.72 / 0.0036 | Unverified | Unverified |
| [Inceptron](https://www.inceptron.io/privacy) | `inceptron/fp4` | fp4 | 0.18 / 0.8 / 0.006 | ZDR | No |
| [DigitalOcean](https://www.digitalocean.com/legal/privacy-policy) | `digitalocean` | unknown | 0.195 / 0.78 / 0.0039 | ZDR | No |
| [Ionstream](https://ionstream.ai/privacy-policy/) | `ionstream` | unknown | 0.21 / 0.62 / 0.0105 | ZDR | No |
| [Crusoe](https://legal.crusoe.ai/open-router#cloud-privacy-policy) | `crusoe/fp8` | fp8 | 0.2117 / 0.876 / 0.00511 | ZDR | No |
| [Featherless](https://featherless.ai/privacy) | `featherless/fp8` | fp8 | 0.225 / 0.9 / 0.006 | ZDR | No |
| [PrimaLabs](https://www.primalabs.ai/privacy) | `primalabs` | unknown | 0.24 / 0.96 / 0.0048 | ZDR | No |
| [Modal](https://modal.com/legal/privacy-policy) | `modal` | unknown | 0.25 / 1 / 0.005 | ZDR | No |
| [Chutes](https://chutes.ai/privacy) | `chutes/fp8` | fp8 | 0.25 / 1.07 / 0.025 | Retains prompts | No |
| [Krea](https://www.krea.ai/privacy-policy) | `krea/fp8` | fp8 | 0.29 / 1.16 / 0.0068 | ZDR | No |
| [PrimeIntellect](https://www.primeintellect.ai/privacy-policy) | `primeintellect` | unknown | 0.294 / 1.14 / 0.007 | ZDR | No |
| [Google](https://cloud.google.com/terms/cloud-privacy-notice) | `google-vertex/global` | unknown | 0.3 / 1.2 / 0.006 | Safety retention | No |
| [Nebius](https://docs.nebius.com/legal/studio/privacy/) | `nebius/fp4` | fp4 | 0.3 / 1.2 / 0.006 | ZDR | Unverified |
| [CoreWeave](https://docs.coreweave.com/policies/terms-of-service/privacy-policy) | `coreweave/fp8` | fp8 | 0.3 / 1.2 / 0.006 | ZDR | No |
| [Near AI](https://near.ai/privacy-policy) | `near-ai` | unknown | 0.3 / 1.2 / 0.006 | ZDR | No |
| [Venice](https://venice.ai/legal/privacy-policy) | `venice/fp8` | fp8 | 0.3 / 1.2 / 0.0075 | ZDR | No |
| [Mistral](https://mistral.ai/terms/#privacy-policy) | `mistral/fp8` | fp8 | 0.3 / 1.2 / 0.007 | ZDR | No |
| [Together](https://www.together.ai/privacy) | `together` | unknown | 0.3 / 1.2 / 0.006 | ZDR | No |
| [Fireworks](https://fireworks.ai/privacy-policy) | `fireworks` | unknown | 0.3 / 1.2 / 0.006 | ZDR | No |
| [BaseTen](https://www.baseten.co/privacy-policy) | `baseten` | unknown | 0.3 / 1.2 / 0.007 | ZDR | No |
| [Parasail](https://www.parasail.io/legal/privacy-policy) | `parasail/fp8` | fp8 | 0.3 / 1.2 / 0.006 | ZDR | No |
| [Together](https://www.together.ai/privacy) | `together/us` | unknown | 0.375 / 1.5 / 0.0075 | ZDR | No |
| [Fireworks](https://fireworks.ai/privacy-policy) | `fireworks/us` | unknown | 0.45 / 1.8 / 0.009 | ZDR | No |
| [Modal](https://modal.com/legal/privacy-policy) | `modal/fast` | unknown | 0.5 / 2 / 0.01 | ZDR | No |
| [Together](https://www.together.ai/privacy) | `together/fast` | unknown | 0.6 / 2.4 / 0.012 | ZDR | No |
| [Morph](https://morphllm.com/privacy) | `morph/fast` | fp8 | 0.6 / 2.4 / 0.014 | ZDR | No |
| [BaseTen](https://www.baseten.co/privacy-policy) | `baseten/fast` | unknown | 0.6 / 2.4 / 0.014 | ZDR | No |

## Two-stage cascade

A follow-up analysis from the cached scores: no model request, no spend, and
nothing fitted. A cheap first stage scores every PR. The frontier reader
rescores only the PRs the first stage ranks highest in their repo. This is an
analysis on development data, not a frozen model. A cascade that ships would be
a later version with its own change-log entry.

### Verdicts

The rule was fixed before any cascade number was computed. A cascade is
"viable" at a share if its macro top-decile capture is within 3 points of the
full frontier reader's (39.4%) and the lower bound of the paired 95% interval
(cascade minus frontier) is above −8 points. Only shares up to 50% decide.

| First stage | Verdict | Smallest viable share | Capture there | Difference (95% interval) | USD a PR there |
| --- | --- | --- | --- | --- | --- |
| GLM 5.3 Flash, stacked | **Viable** | 40% | 37.2% | −2.2 pp (−6.6 to +2.5) | 0.0068 |
| `claude-haiku-5-5`, stacked | **Viable** | 40% | 36.5% | −2.9 pp (−6.1 to +1.5) | 0.0069 |
| Arm 2 `jit_gbm` (free) | **Viable** | 50% | 36.8% | −2.6 pp (−6.8 to +4.4) | 0.0080 |

The cheapest viable configuration is GLM with 40% escalated: 0.0068 USD a PR
against 0.016 for the frontier reader on every PR, both with the frontier
reader through batches. At list price it is 0.0128 against 0.031.

Read this with three cautions:

- **The cheap reader adds little.** A free first stage is viable at 50% for
  0.0080 USD a PR. GLM saves 0.0012 USD a PR over that.
- **The share was picked on the rows it is judged on.** Six shares were tried
  per first stage, and Haiku passes at 40% by 0.1 point. A share chosen for a
  later version should be confirmed on rows this analysis did not use.
- **The cost is probably understated.** It prices an escalated PR as an average
  one. Escalated PRs are not average: for the frontier reader a positive costs
  0.049 USD at list price against 0.031 for a random row.

### Results by share

3,844 held-out rows (1,728 positives, 12 repos), standing for about 86,500 PRs
by weight. "Recall" is the weighted share of positives inside the escalated
set, averaged over repos: the ceiling on what the cascade can capture. "Rows"
is the unweighted number of held-out rows escalated. Cost is first-stage cost
plus share times 0.016 (batch) or 0.031 (list).

**GLM 5.3 Flash, stacked score** (alone: 30.0%, 0.0004 USD a PR)

| Share | Capture | Cascade minus frontier | Recall | Rows | USD batch / list | Brier | ECE | Viable |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 10% | 29.1% | −10.3 pp (−15.4 to −0.4) | 30.0% | 750 | 0.0020 / 0.0035 | 0.0162 | 0.0120 | no |
| 20% | 33.9% | −5.5 pp (−10.7 to +1.2) | 46.8% | 1,224 | 0.0036 / 0.0066 | 0.0161 | 0.0112 | no |
| 30% | 34.1% | −5.3 pp (−9.4 to +0.4) | 58.3% | 1,651 | 0.0052 / 0.0097 | 0.0161 | 0.0110 | no |
| 40% | 37.2% | −2.2 pp (−6.6 to +2.5) | 68.3% | 2,025 | 0.0068 / 0.0128 | 0.0161 | 0.0107 | yes |
| 50% | 37.9% | −1.5 pp (−4.6 to +2.6) | 75.1% | 2,386 | 0.0084 / 0.0159 | 0.0161 | 0.0108 | yes |
| 75% | 39.1% | −0.3 pp (−1.4 to +1.9) | 90.6% | 3,162 | 0.0124 / 0.0237 | 0.0160 | 0.0096 | (yes) |

**`claude-haiku-5-5`, stacked score** (alone: 25.5%, 0.0005 USD a PR through batches)

| Share | Capture | Cascade minus frontier | Recall | Rows | USD batch / list | Brier | ECE | Viable |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 10% | 24.3% | −15.1 pp (−20.1 to −3.4) | 25.5% | 688 | 0.0021 / 0.0041 | 0.0163 | 0.0129 | no |
| 20% | 33.1% | −6.3 pp (−12.0 to +1.1) | 45.3% | 1,192 | 0.0037 / 0.0072 | 0.0162 | 0.0127 | no |
| 30% | 34.8% | −4.6 pp (−8.8 to +1.6) | 59.8% | 1,633 | 0.0053 / 0.0103 | 0.0162 | 0.0122 | no |
| 40% | 36.5% | −2.9 pp (−6.1 to +1.5) | 68.7% | 2,013 | 0.0069 / 0.0134 | 0.0161 | 0.0115 | yes |
| 50% | 37.9% | −1.5 pp (−3.9 to +1.6) | 77.6% | 2,406 | 0.0085 / 0.0165 | 0.0161 | 0.0113 | yes |
| 75% | 38.6% | −0.8 pp (−2.1 to +1.4) | 90.8% | 3,173 | 0.0125 / 0.0243 | 0.0161 | 0.0099 | (yes) |

**Arm 2 `jit_gbm` score** (alone: 20.2%, free)

| Share | Capture | Cascade minus frontier | Recall | Rows | USD batch / list | Brier | ECE | Viable |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 10% | 18.0% | −21.4 pp (−27.5 to −8.8) | 20.2% | 580 | 0.0016 / 0.0031 | 0.0165 | 0.0144 | no |
| 20% | 27.3% | −12.1 pp (−19.0 to −1.7) | 38.4% | 1,093 | 0.0032 / 0.0062 | 0.0163 | 0.0120 | no |
| 30% | 29.4% | −10.0 pp (−16.2 to −0.0) | 48.0% | 1,495 | 0.0048 / 0.0093 | 0.0162 | 0.0110 | no |
| 40% | 34.5% | −4.9 pp (−9.2 to +3.7) | 62.3% | 1,888 | 0.0064 / 0.0124 | 0.0161 | 0.0097 | no |
| 50% | 36.8% | −2.6 pp (−6.8 to +4.4) | 71.1% | 2,241 | 0.0080 / 0.0155 | 0.0161 | 0.0098 | yes |
| 75% | 38.1% | −1.3 pp (−3.5 to +4.5) | 87.5% | 3,083 | 0.0120 / 0.0232 | 0.0161 | 0.0094 | (yes) |

75% meets both parts of the rule for each first stage but does not decide.
The frontier reader on every PR has Brier 0.0160 and ECE 0.0096.

- **Recall is the limit at small shares.** At 10% the escalated set is the top
  decile, so the frontier reader only reorders rows already chosen and capture
  is the first stage's own. GLM puts 68% of positives in its top 40%.
- **Probability.** An escalated PR carries the frozen 0.2.0 probability. Any
  other PR carries the first stage's own: the GLM or Haiku stacked probability,
  or arm 2's. All are fitted to the same target on the same training rows, so
  each is a probability of being reverted or repaired within 30 days, and
  Brier and ECE stay close to the frontier reader's. They are not comparable
  across the line: the ranking puts every escalated PR first, but a PR that
  was not escalated can carry a higher probability than one that was.

### How it was computed

- **Scores.** The cached fold predictions of `eval_arm5_v2_dev.py` and
  `eval_cheaper_readers.py`: same training rows, held-out rows, weights and
  leave-repo-out folds as 0.2.0, so no score comes from a model fitted on the
  row's own repo. No held-out row lacked a score.
- **Escalated set.** Within a repo, rows are sorted by first-stage score. A row
  is escalated when the weight ranked above it is less than the share times
  the repo's total weight. The row on the line is included, so the escalated
  weight runs about 0.3 points over each share.
- **Weights.** Held-out rows are every positive plus 2.5% of negatives. Shares,
  recall and cost are in terms of all PRs only if the sample weights are
  right: one sampled negative stands for about 40 PRs.
- **Bootstrap.** The same two-stage bootstrap (repos, then rows; 2,000
  resamples). The escalated set is the one chosen on the full held-out rows;
  it is not chosen again inside each resample, so the intervals leave out the
  variation in where the line falls.
- **Checks.** With nothing escalated each cascade reproduces its first stage
  (30.0%, 25.5%, 20.2%); with everything escalated it reproduces 39.4%.
- **GLM caveats carry over.** GLM has no after-cutoff rows and ran on a 4-bit
  endpoint, so there is no after-cutoff cascade figure for it.

Numbers are in `hok-3028-cascade.json`, written by
`scripts/arbiter/eval_cascade.py`.

## Method

- **Rows.** The 12,362 development sample rows the frontier reader answered for
  0.2.0: every positive and 2.5% of the negatives. 8,016 are stacker training
  rows and 3,844 are held-out rows, across 12 repos.
- **Request.** The frontier arm's instructions, answer schema, merge-time
  state, output limit and parsing rule are imported from the frozen code
  (`llm_arm`, `jev_state`), not copied. Only the model changes, and what the
  provider's API requires.
- **Recipe.** The frozen 0.2.0 stacker, refitted per reader: a logistic
  regression on the feature model's log-odds and the log-odds of the reader's
  stated probability. Same training rows, held-out rows, weights and
  leave-repo-out folds as `eval_arm5_v2_dev.py`, and the same two-stage
  bootstrap (repos, then rows; 2,000 resamples). No other stacker was tried and
  no prompt was tuned.
- **Check.** The script recomputes the frontier reader on the same folds and
  reproduces the published 0.2.0 numbers: 39.4% stacked, 37.4% stated, Brier
  0.0160, ECE 0.0096.
- **Unanswered rows** (rule fixed before the run; no held-out row needed it): the
  stacked score falls back to the frozen recipe's feature-only logistic, and
  the row is ranked last by stated probability.
- **Spend.** 28.32 USD in total, under the shared 100 USD cap. The DeepSeek
  readers are capped at 20 USD together within that total
  (`cheaper_readers.Budget`); they spent 15.36 USD.

Target cr-0.2.0, reverted or repaired within 30 days. Numbers are in
`hok-3028-cheaper-readers.json`, written by
`scripts/arbiter/eval_cheaper_readers.py`.

## Running it

```bash
export ANTHROPIC_API_KEY=... OPENROUTER_API_KEY=... HOKUSAI_SCAN_CMD=...
python scripts/arbiter/run_cheaper_readers.py --reader haiku --sync-first 200 --batch
python scripts/arbiter/run_cheaper_readers.py --reader kimi --limit 100
python scripts/arbiter/run_cheaper_readers.py --reader glm
python scripts/arbiter/run_cheaper_readers.py --reader deepseek --limit 100 --stop-if-projected-over 15
python scripts/arbiter/run_cheaper_readers.py --reader deepseek-sail --workers 96
python scripts/arbiter/eval_cheaper_readers.py --readers haiku glm deepseek-sail --pilots kimi deepseek \
  --public-out docs/arbiter/hok-3028-cheaper-readers.json
```

Answers go to `~/.hokusai-private/hok-3028-cheaper-readers/<reader>/`. The
caches name repos and must stay outside git and cloud-synced folders.

## Disclosures

- The redacted merge-time state of 12,362 public-repo development PRs was sent
  to the Anthropic API, and to OpenRouter and Wafer: all 12,362 for GLM and
  100 for Kimi. OpenRouter and Particle AI received the 100 DeepSeek pilot
  rows, and OpenRouter and Sail Research all 12,362. These are rows already sent to Anthropic for 0.2.0.
- Data terms as read on 2026-11-30 and 2026-12-01: Anthropic does not train on API inputs by
  default. OpenRouter's privacy pages state no default retention period for
  synchronous requests. Wafer's terms state neither a retention period nor a
  position on training, and its privacy policy could not be read.
- This session never opened the evaluation slice file, never listed a folder
  keyed by repo, and printed no development repo name.
- `rework-risk/0.1.0`, `rework-risk/0.2.0`, arms 1–4 and the arm registry are
  unchanged. `run_gate.py` was not run.
