# How often AI coding agents' merged PRs get reworked: method

**Method version:** `agent-reliability-1.1.0` · **Attribution protocol:** `2.0.0` · **Outcome:** `cr-0.2.0` · **Snapshot:** `hok-3612-315f4f0c922f` · **Status:** version 1.0.0 approved by the owner 2026-12-11 (HOK-3613); 1.1.0 is the HOK-3784 correction

This note explains how the agent reliability pages compute each number. It is written for a public reader: a vendor checking its own figure, a researcher reusing the dataset, or a maintainer whose repo is in the sample. Sections 1–8 become the public method page (HOK-3617). Section 9 is the publication gate. The owner decisions that changed the original proposal are recorded at the end.

**Correction, 2026-12-27 (1.1.0).** Attribution protocol 1.0.0 missed general Cursor and Copilot marks, so 21,004 agent PRs were not counted as agent PRs. Protocol 2.0.0 counts them. The headline comparison holds: agent PRs are reworked about as often as comparable unmarked PRs (ratio 1.03, 95% interval 0.93–1.15; it was 0.98, 0.89–1.08). Individual agents changed, most of all GitHub Copilot, from 0.61 to 1.00. The error was reported by Kumar Ganduri. The sections below give the corrected figures.

Results are in [`hok-3784-agent-reliability-result.json`](hok-3784-agent-reliability-result.json); the superseded 1.0.0 results stay in [`hok-3613-agent-reliability-result.json`](hok-3613-agent-reliability-result.json). Code: `src/arbiter/agent_reliability.py`.

---

## 1. What is measured

For each merged pull request, we ask one question: **was it reverted or explicitly repaired within 30 days of merging?** The definition is `cr-0.2.0`. It counts reverts, and follow-up PRs that state they fix the merged change. We also report 14 and 60 days.

What this measure does not claim:

* **A reworked PR was not necessarily wrong.** Teams revert for many reasons, including changed plans.
* **A PR that held up was not necessarily good.** Problems found later, or fixed without saying so, are not counted.
* **It does not review, grade or judge code.** It records what happened to the code after it merged.

## 2. Who is counted

**The scan.** 200 public GitHub repositories, chosen in HOK-3612 for agent activity (150) and ordinary PR traffic (50). They include the five repos with earlier published reports. The window is PRs merged 1 April to 31 July 2026. Outcomes were read on 1 October 2026, so every 30-day window had closed.

**Eligible PRs.** Merged into the main line in the window, with the 30-day outcome resolved. Dependency-update bots (Renovate, Dependabot and similar) are excluded. That leaves 322,806 eligible PRs.

**Agent PRs.** A PR counts toward an agent when it carries a signal that names that agent. Examples: a co-author trailer, a branch prefix the agent creates, the agent's bot account, or a footer the agent writes. Attribution protocol 2.0.0 (HOK-3611, HOK-3784) defines these signals. A Cursor or Copilot mark counts however the tool was used, because the mark names the tool, not the product. Bot-authored PRs count here, because for GitHub Copilot, Cursor and much of Devin and Jules, the bot account is the agent.

**Several agents.** A PR that two or more tools marked is an agent PR named `multiple`, with the tools listed. It counts toward no single agent and is never ranked.

**The comparison group.** PRs with no agent signal that were not opened by a bot. **No signal does not mean a person wrote it.** It means we don't know. Some of these PRs used an agent that left no mark. Unmarked bot PRs (release and sync bots, 23,280 PRs) are left out of the comparison. So are 478 PRs whose only mark is `copilot@github.com`: VS Code 1.117 and 1.118 added that line by default, whether or not AI was used, so it is evidence of neither.

**Coverage.** Every rate is shown with the sample size behind it and with attribution coverage for the same PRs:

| | PRs | Share of eligible |
| -- | --: | --: |
| Eligible | 322,806 | 100% |
| Named agent, one or several | 123,674 | 38.3% |
| Unknown provenance | 199,132 | 61.7% |

| Agent | Marked PRs | Main signals |
| -- | --: | -- |
| Claude Code | 62,441 | Co-author trailer (most PRs), PR body footer |
| GitHub Copilot | 18,258 | Co-author trailer (66%), bot account and branch prefix (45%), Copilot Autofix (11%) |
| Codex | 17,681 | Branch prefix (99%) |
| Cursor | 11,381 | Co-author trailer (83%), commit author (59%), branch prefix (56%), bot account (18%) |
| Devin | 7,508 | Branch prefix, commit author, bot account |
| *Multiple agents* | 3,702 | Marks of two or more tools |
| Jules | 2,703 | Commit author, bot account |

## 3. How agents are compared

Raw rates mislead. Agents work in different repos, and repos differ greatly: among repos with at least 200 comparison PRs, the comparison group's 30-day rework rate runs from 0% to 8.5%, and the middle 80% of repos span 0.3% to 4.2%. An agent used mostly in high-rework repos looks worse than one used in quiet repos, whatever its work is like.

So each agent PR is compared with **unmarked PRs in the same repo and of a similar size**:

1. **Size buckets** use lines touched, with fixed edges: under 10, 10–49, 50–199, 200–999, and 1,000 or more.
2. **Expected rework.** For each agent PR, the expected rework is the comparison group's rate in the same repo and size bucket. Small buckets borrow strength: the bucket rate is pulled toward the repo's rate, and a small repo's rate toward the overall rate, by the weight of 20 PRs.
3. **Per repo,** the agent's observed rework divided by expected rework gives a ratio. A ratio of 1.0 means the agent's PRs were reworked as often as comparable unmarked PRs in the same repos.
4. **Pooling across repos** uses a random-effects model (DerSimonian–Laird). Each repo's ratio is weighted by its precision, with a between-repo variance term that keeps any one repo from setting an agent's number.
5. **Adjusted rate** = pooled ratio × the comparison group's overall rate (2.17% at 30 days). It reads as "the rework rate this agent would have on the comparison group's mix of repos and sizes."

We publish the **raw rate** and the **adjusted rate** side by side.

**Does task difficulty explain the gaps?** We re-ran the comparison with stricter matching: on whether the PR changed tests, and on whether it touched files with recent fix commits (a sign of fragile code). The ratios moved by 0.05 or less (§7, table 3), so the ranking doesn't depend on these choices.

## 4. Intervals and ranking

**Intervals.** Every figure has a 95% interval from a bootstrap that resamples whole repos 1,000 times. Outcomes cluster by repo, so resampling single PRs would make intervals look about 8 times too precise in variance terms (median design effect 7.9).

**Ranking rule.** Two agents are ranked apart only when the interval for the ratio between them excludes 1. Otherwise the table shows them as not distinguishable.

We planned to use a simpler rule: rank apart only when the two agents' own intervals don't overlap. On this data it ranks no one apart. An imprecise agent with a wide interval sits between the others and chains everyone into one group, even agents that differ clearly. Comparing each pair directly is the standard test and the one we use.

## 5. Publication thresholds

**Leaderboard.** An agent is ranked when it has all three:

* at least **1,000** eligible marked PRs,
* at least **30** reworked PRs, and
* marked PRs in at least **10** repos.

Rework is rare: about 2 in 100 PRs. The number of rework events, not the number of PRs, sets the precision. An agent with 2,700 PRs but 22 rework events gets an interval too wide to place it. Agents below the threshold are listed as "not enough data yet", with their counts.

**Cells elsewhere** (an agent within one repo, or one month): show the rate and its interval only from **250** marked PRs. Below that, show counts ("3 of 212 reworked") and no rate. A rate on 20 PRs at a 2% base would rest on less than one expected event.

| PRs | Expected rework at 2.1% | 95% half-width, one repo | 95% half-width, across repos |
| --: | --: | --: | --: |
| 20 | 0.4 | ±6.2 pts | ±18.4 pts |
| 100 | 2.1 | ±2.8 pts | ±8.2 pts |
| 250 | 5.2 | ±1.8 pts | ±5.2 pts |
| 500 | 10.3 | ±1.2 pts | ±3.7 pts |
| 1,000 | 20.7 | ±0.9 pts | ±2.6 pts |
| 5,000 | 103 | ±0.4 pts | ±1.2 pts |

The across-repos column applies to raw pooled rates. Adjusted ratios are much tighter, because comparing within repos removes most of the between-repo variance.

## 6. Change over time

Agent use is growing fast. Named-agent PRs rose from 37% of compared PRs in April to 44% in July. Part of that rise is disclosure, not use: Cursor's co-author marks became about four times as common in the week of 4 May 2026. Rework rates also move from month to month. A pooled four-month number can hide a trend, so every agent page also shows the ratio **by month**, under the cell threshold above.

Each monthly report pins the method version and the snapshot it used. Changes to the method go in a dated version history, and earlier reports are not silently recomputed.

## 7. Results on the 200-repo snapshot (30 days)

**Table 1. Rework within 30 days, April–July 2026**

| Agent | Eligible PRs | Reworked | Raw rate | Ratio to comparable unmarked PRs | Adjusted rate | Repos |
| -- | --: | --: | --: | --: | --: | --: |
| Devin | 7,460 | 95 | 1.27% | 0.68 (0.56–0.90) | 1.48% (1.22–1.94) | 33 |
| Codex | 17,555 | 293 | 1.67% | 0.80 (0.69–0.91) | 1.73% (1.49–1.98) | 144 |
| GitHub Copilot | 18,089 | 419 | 2.32% | 1.00 (0.81–1.33) | 2.17% (1.76–2.88) | 133 |
| Claude Code | 62,166 | 1,447 | 2.33% | 1.07 (0.96–1.19) | 2.31% (2.08–2.57) | 183 |
| Cursor | 11,295 | 229 | 2.03% | 1.09 (0.78–1.49) | 2.35% (1.69–3.23) | 129 |
| *Jules (not enough data)* | 2,636 | 22 | 0.83% | 1.02 (0.27–1.41) | — | 14 |
| *Multiple agents (not ranked)* | 3,664 | 101 | 2.76% | 1.17 (1.01–1.32) | — | 145 |
| *Comparison: unmarked* | 174,405 | 3,776 | 2.17% | 1.00 | 2.17% | 196 |

**Table 2. Which agents can be ranked apart (30 days)**

| Agent | Higher rework than | Not distinguishable from |
| -- | -- | -- |
| Claude Code | Codex, Devin | Cursor, Copilot |
| Cursor | Devin | Claude Code, Codex, Copilot |
| GitHub Copilot | Devin | Claude Code, Codex, Cursor |
| Codex | — | Devin, Cursor, Copilot |
| Devin | — | Codex |

**Codex and Devin** are reworked less often than comparable unmarked PRs. **Claude Code, Cursor and GitHub Copilot** are reworked about as often. The two groups are not cleanly separate: Claude Code differs from both Codex and Devin, but Cursor and Copilot differ from Devin only. At 60 days the pairs are the same. At 14 days Claude Code and Copilot each separate from Codex and Devin, and Cursor separates from none.

Under 1.0.0, Copilot had the lowest ratio (0.61) because only its cloud agent was counted, and 54% of those PRs came from one repo. With its editor and command-line marks included, the largest repo holds 28% of its PRs.

**Table 3. Sensitivity of the ratio to what is matched on**

| Matched within repo on | Claude Code | Codex | Cursor | Devin | Copilot |
| -- | --: | --: | --: | --: | --: |
| Nothing else | 1.12 | 0.82 | 1.09 | 0.71 | 1.06 |
| Size (primary) | 1.07 | 0.80 | 1.09 | 0.68 | 1.00 |
| Size and tests changed | 1.06 | 0.79 | 1.07 | 0.73 | 0.98 |
| Size and recent fixes to touched files | 1.05 | 0.79 | 1.08 | 0.65 | 0.99 |

**Table 4. Ratio by month (observed ÷ expected, PR-weighted)**

| Agent | Apr | May | Jun | Jul |
| -- | --: | --: | --: | --: |
| Claude Code | 1.17 | 1.04 | 1.07 | 1.00 |
| Codex | 0.67 | 0.61 | 0.61 | 0.91 |
| Cursor | 0.62 | 1.89 | 1.30 | 0.72 |
| Devin | 0.77 | 0.55 | 0.67 | 0.49 |
| GitHub Copilot | 1.38 | 0.92 | 0.83 | 1.00 |

Codex's ratio rose in July, as its volume grew by a third. The October refresh (HOK-3657) will show whether that holds. Cursor's months are uneven: April rests on 7 rework events, and May on 97. Jules is left out: each of its months rests on 1 to 9 events, too few for a monthly ratio to mean much.

## 8. What this cannot tell you

* **Marker bias.** Agents disclose themselves differently. Claude Code adds a co-author trailer by default, so most of its PRs are visible, including quick fixes. Codex is identified mainly through its branch prefix, which picks up cloud tasks but not local use. An agent whose casual use is more visible may look worse for that reason alone. We report signal types per agent so readers can judge this.
* **Disclosure changes.** Tools change how they mark work, as Cursor did in May 2026 (§6). A trend in marked PRs mixes use with disclosure.
* **Unknown provenance is large.** 62% of eligible PRs carry no agent signal. Some used agents, so the comparison group is a mix, not a human baseline.
* **Selection.** Most repos were chosen because they use agents heavily. Teams that disclose agent use may review it differently from teams that don't.
* **Tasks.** We match on repo and size, not on what the task was. An agent given harder or riskier tasks within a repo will look worse. Matching on tests and fragile files (table 3) didn't change the picture, but other differences may remain.
* **The outcome is narrow.** `cr-0.2.0` sees reverts and stated fixes within the window, not silent fixes or later problems.
* **Attribution precision** is being audited independently (HOK-3624). Until that audit reports, a misattributed PR counts toward the wrong agent.

## 9. Publication gate for agent pages

This replaces the 60% repo-wide attribution cutoff for the agent pages, per the 2026-12-07 decision. An agent figure is published only when all of these hold:

1. **Minimum sample.** The leaderboard and cell thresholds in §5, applied to the eligible marked PRs behind the displayed number.
2. **Stratified comparison.** Within repo and size, pooled with repo effects, with raw and adjusted rates and intervals, reported by month (§3, §4, §6).
3. **Coverage disclosure.** Beside every published rate: the marked sample size, attribution coverage as numerator and eligible denominator for the same cohort and period, the per-agent signal mix and the unknown share. Unmarked provenance is described as unknown.
4. **The method page is live, and the vendor has had its right of reply** (HOK-2836, HOK-3621).

## 10. Answers to the HOK-3523 questions

1. **Confounds.** The repo is the dominant confound. Raw intervals are wide because of it. Repo-and-size matching is the primary comparison. Test changes and file fragility were tested and move ratios by 0.05 or less.
2. **Drift.** Report the ratio by month (§6). The pooled figure covers the whole window and carries its dates.
3. **Marker bias.** Stated as a limit, with signal mix per agent (§8). It can't be corrected from this data.
4. **Pooling.** A random-effects model across repos on within-repo ratios. Neither a micro average (big repos dominate) nor a plain macro average (tiny repos are noisy).
5. **Sample.** 2,606 agent-marked rework events at 30 days. Five agents clear the threshold. Intervals on the ratio are about ±0.1 to ±0.4, narrow enough to separate some pairs (table 2).
6. **Where it appears.** On the leaderboard and agent pages, and in each repo report as within-repo counts. The method page carries the full detail.
7. **The HOK-2836 reasoning.** The pages name vendors, so the full conditions apply: published method, right of reply, a 50-repo minimum (met: 200).

---

## Owner decisions (approved 2026-12-11)

1. **Ranking rule:** replace "intervals overlap" with "the pairwise interval excludes 1" (§4). Under the overlap rule nothing would be ranked.
2. **Leaderboard threshold:** add "≥30 rework events and ≥10 repos" to "≥1,000 PRs" (§5). Under this rule Jules is listed as not enough data, and five agents are ranked. Gate A needs four.
3. **Cell threshold:** raise it from 20 to 250 PRs, with counts only below that. Under the HOK-3620 indexing gate, about 96 of the 200 repo reports would be indexable at 250, against 188 at 20 and 51 at 500.
4. **Headline wording:** the leaderboard leads with tiers rather than a strict 1-to-5 order, since only some pairs separate.

## Version history

* **1.1.0 (2026-12-27, HOK-3784).** Attribution protocol 2.0.0. `multiple` is reported but not ranked. PRs with only VS Code's automatic Copilot line leave the comparison group. The estimator, thresholds and outcome are unchanged. Dataset release `2026-12.1` replaces `2026-12`, which stays available.
* **1.0.0 (2026-12-11, HOK-3613).** First version. Attribution protocol 1.0.0.

## Reproduce

```bash
python -m src.arbiter.agent_reliability \
  --export <export>/derived/pilot.pr-rows.jsonl \
  --corpus <rollout>/corpus \
  --snapshot hok-3612-315f4f0c922f \
  --bootstrap 1000 \
  --out docs/arbiter/hok-3784-agent-reliability-result.json
```

The export digest is recorded in the result (`9d03e818…`). It is the same 200-repo snapshot, re-attributed with hokusai-sdk `08e3ecd`. The run makes no network calls and writes aggregates only: no repo names, PR numbers or text.
