# Training on the PRs of repos that agree to it

A repo can get free Rework Risk scores in exchange for letting us train on its PRs
(HOK-3646). **It is switched off**, and must stay off until the list at the end is done.

## What happens to a PR

| When | What we keep |
|---|---|
| A free score under a training grant | PR number, the scored commit and its base. No text. |
| 30 days after the merge | Its outcome is worked out. If the PR is kept, its text is stored without secrets, with the outcome. |
| A training run uses it | A record that this run used it. |
| The grant is withdrawn | Every PR that no run used is deleted, at once. PRs that a run used stay, and later models can use them. |

Code: `src/api/services/rework_training.py`. Tables: `rework_training_grants`,
`rework_training_contributions`, `rework_training_uses`.

- **Only free scores count.** The auth service answers `"program": "contributing"` when the
  training budget paid. A score anyone paid for never enters training.
- **Only the final commit counts.** The PR must have been merged into the default branch at a
  commit we scored. Bots' PRs are left out, as in the public data.
- **Few PRs are stored.** Training uses every repaired PR and 2.5% of the others, so the rest are
  dropped without storing anything. To find repairs we read the titles and descriptions of PRs
  merged since, in memory only.
- **Test repos stay out.** A repo in `held-out.json` is never stored or exported, whatever it
  agreed to. Without that file nothing is stored.
- **Storing, exporting and withdrawing take the same lock**, so a PR cannot be stored or used
  after its grant ends. A failed deletion raises `REWORK_RISK_ALERT` and is tried again hourly.

## The outcome

`src/arbiter/rework_outcome.py` is a port of `cr-0.2.0` from hokusai-sdk's `corrective.ts`. After
changing either, compare them:

```sh
python scripts/arbiter/rework_outcome_parity.py --sdk ../hokusai-sdk --repos 1500
```

One input differs. The SDK reads when an issue first mentioned a PR from GitHub's cross-reference
events; this reads it from the issue's own text and comments.

The rules need the text of issues that fixes closed, so **the GitHub App needs the Issues
read permission**. Without it nothing is labelled: PRs wait, `REWORK_RISK_ALERT` is raised, and
after 14 failed days they are dropped.

## Secrets

`src/arbiter/secret_scrub.py` removes known key formats, private keys, values named like secrets,
passwords in URLs, long random-looking strings and email addresses. Files such as `.env` and
`*.pem` are left out whole. No pattern list finds everything, and the consent text says so.

## Using them in a training run

Contributed PRs are never used on their own initiative. Just before a run starts, in the
API's container:

```sh
python -m src.arbiter.rework_contributions export --run <snapshot_id>
```

From then on those PRs count as trained on. The run fetches `exports/<snapshot_id>.jsonl` by itself.
If the run does not train after all, delete its run directory on the training server, then:

```sh
python -m src.arbiter.rework_contributions release --run <snapshot_id>
```

That also deletes PRs whose grant was withdrawn meanwhile. The run writes
`contributed-repos.json`, digests only. Add them to `training_repositories` in the next model's
manifest: it is what stops us from telling these repos that the model never saw them.

## Before turning it on

1. The Terms cover training, reviewed by a lawyer, and the website's text matches them.
2. The contributing budget exists and has the agreed amount (`CONTRIBUTING_SCORING_BUDGET_ID`).
3. The GitHub App has Issues read, and installers have approved it.
4. `held-out.json` is in the training bucket: a JSON list of `repo_digest` for each held-out repo.
5. `REWORK_TRAINING_ENABLED` is `true` on the API.
6. `CURRENT_TERMS_VERSION` here equals `TRAINING_TERMS_VERSION` in the website.
7. The website's `REWORK_TRAINING_ENABLED` is `true`. Do this last.
