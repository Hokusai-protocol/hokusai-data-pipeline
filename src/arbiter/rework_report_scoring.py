"""Score a repository window for a report with the fine-tuned Rework Risk model (HOK-3722).

A report and the live Check score with the same model. This module reuses the live scorer's
pieces (``rework_live.fine_tuned``): the manifest the API loads, its prompt builder, its three
seeds and ``fine_tuned.reading``, which turns their log-odds into the served probability. A
report row and a live score for the same prompt are therefore the same number.

What differs from the live Check is the change that is read. A report is a backtest of merged
PRs, so each PR is read as it was at its merge, from the corpus clone (``jev_state``), as in
training and in HOK-3659's threshold rows. The live Check reads an open PR at its head.

**Training overlap.** The manifest lists the repos the model trained or validated on, as
hashes. A repo in that list is refused, so no report built here can claim to be out of sample
for it. ``trained_on`` answers the same question for a list of repos, and names only the repos
that pass: it never lists a training repo, and it says nothing about held-out repos, which the
manifest does not list. The report command also refuses every repo in its corpus manifests,
held-out ones included, with one reason for both.

**Private repos.** Scoring sends PR text to Tinker. A private repo needs a consent record for
it under the current disclosure, which names Tinker (``rework_consent``). The scores file
records the disclosure version it ran under. Obvious secrets are replaced first
(``secret_text``), as in the live Check.

**Spend.** Each reading's list price is known before it is asked for: prompt tokens times
three seeds. A pass never asks for more than its cap. Readings are cached by prompt, so a
re-run pays for nothing it already has.

Nothing here logs or writes PR text. The cache and the scores file hold numbers and hashes.
"""

from __future__ import annotations

import fcntl
import json
import math
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import pandas as pd

from src.arbiter import jev_state as js
from src.arbiter.outcome_scale import PROMPT_TOKENS, SEEDS
from src.arbiter.rework_consent import ConsentError, check_consent_record
from src.arbiter.rework_live import fine_tuned as ft
from src.arbiter.rework_model import file_sha256, repo_digest, write_artifact
from src.arbiter.rework_scoring import REPO_PATTERN, _timestamp, _window_rows

SCHEMA_VERSION = "rework_risk_scores/1.2.0"
TARGET = "cr-0.2.0"
HORIZON_DAYS = 30
WORKERS = 8

# What the manifest does not hold: the training cutoffs. Keyed by version, so a retrained model
# without its own entry cannot be reported on. Sources, all in this repo's docs/arbiter:
# hok-3625-outcome-model-200-repo-plan.md (data), hok-3625-held-out-result.md (training run),
# hok-3659-flag-threshold-result.md (threshold). Times are bounds, never earlier than the truth:
# every training row merged before 2026-08-01 (the HOK-3612 snapshot and the HOK-3022 cohort
# both end there), labels were last read on 2026-10-20 (HOK-3028's development labels; the
# snapshot's were read on 2026-10-01), and training ran from 11 to 15 December 2026. The rows
# hash is the HOK-3612 snapshot's training view as handed over (``handoff.json``); the pooled
# model also trained on HOK-3028's development rows and spent sealed slice.
PROVENANCE: dict[str, dict[str, Any]] = {
    "rework-risk/0.3.0": {
        "training_rows_sha256": "0bb5cd2e00d263269466890bc9c216f8501d219b3a259ab752186c838cc300bf",
        "training_rows_merged_before": "2026-08-02T00:00:00Z",
        "label_as_of": "2026-10-20T00:00:00Z",
        "training_dataset_created_at": "2026-12-16T00:00:00Z",
        "base_model_released": "2026-11-20",
        "threshold_source": "HOK-3659, docs/arbiter/hok-3659-flag-threshold-result.json",
    }
}


class TrainingOverlapError(ValueError):
    """The repo is in the model's training data, so a report on it is not out of sample."""


def _manifest(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text())
    if value.get("format") != ft.MANIFEST_FORMAT:
        raise ValueError("Not a fine-tuned Rework Risk manifest")
    if value.get("model_version") not in PROVENANCE:
        raise ValueError("This model version has no recorded training provenance")
    return value


def is_fine_tuned(path: Path) -> bool:
    """Whether ``--model`` names the fine-tuned model's manifest rather than a fitted file."""
    return path.suffix == ".json"


def trained_on(manifest: Path, repos: Iterable[str]) -> dict[str, Any]:
    """Check repos against the training list, and name only those the model never trained on."""
    value = _manifest(manifest)
    trained = frozenset(value["training_repositories"])
    asked = sorted(set(repos))
    if any(not REPO_PATTERN.fullmatch(r) for r in asked):
        raise ValueError("Expected GitHub owner/repository names")
    unseen = [r for r in asked if repo_digest(r) not in trained]
    return {
        "model_version": value["model_version"],
        "model_file_sha256": file_sha256(manifest),
        "repos": len(asked),
        "trained_on": len(asked) - len(unseen),
        "not_trained_on": unseen,
    }


def _consent(repo: str, visibility: str, path: Path | None) -> dict[str, str] | None:
    """Return what the scores file records about consent. Refuse before anything is read."""
    if visibility == "public":
        return None
    if visibility != "private":
        raise ValueError("Visibility must be public or private")
    if path is None:
        raise ValueError("Private repository scoring requires a consent file")
    try:
        record = json.loads(path.read_text())
        # A file states its own version; it must be the current disclosure, which names Tinker.
        check_consent_record(record, repo, claimed_version=record.get("disclosure_version"))
    except ConsentError as error:
        raise ValueError(f"Invalid consent file for private repository ({error.reason})") from None
    except (OSError, ValueError, TypeError, AttributeError):
        raise ValueError("Invalid consent file for private repository") from None
    return {"disclosure_version": record["disclosure_version"], "when": record["when"]}


def _read_cache(path: Path, model_sha256: str) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return found
    for line in path.read_text().splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # a crash cut the line short; the reading is asked for again
        if record.get("model_file_sha256") == model_sha256:
            found[record["prompt_sha256"]] = record
    return found


def _states(
    rows: pd.DataFrame, corpus: Path, repo: str, *, private: bool
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], Counter]:
    """Return each PR's merge-time state, and count the PRs that have none, by reason."""
    states, missing = [], Counter()
    for row in rows.to_dict("records"):
        if row["base_sha"] is None:
            missing["no_base_sha"] += 1
            continue
        try:
            built = js.state_for_row(
                corpus_root=corpus,
                repo=repo,
                pr_number=int(row["pr_number"]),
                base_sha=row["base_sha"],
                merge_sha=row["merge_sha"],
                as_of=row["as_of"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                private=private,
            )
        except js.StateUnavailableError:
            missing["diff_unavailable"] += 1
            continue
        states.append((row, built.state))
    return states, missing


def _choose(wanted: dict[str, ft.Prompt], cap_usd: float) -> tuple[list, list]:
    """Reserve each reading's exact price before asking, so a pass never passes its cap."""
    budget, chosen, left_out = cap_usd, [], []
    for sha, prompt in wanted.items():
        price = ft.cost_usd(prompt)
        if price <= budget + 1e-12:
            budget -= price
            chosen.append((sha, prompt))
        else:
            left_out.append(prompt)
    return chosen, left_out


def _ask(
    served: ft.FineTunedModel, chosen: list, cache: Path, model_sha256: str
) -> list[dict[str, Any]]:
    """Ask for every chosen reading. Each answer is cached as it comes, so none is paid twice."""
    got: list[dict[str, Any]] = []
    failure: ft.ScoreError | None = None

    def one(sha: str, prompt: ft.Prompt) -> dict[str, Any]:
        reading = served.read(prompt)
        return {
            "prompt_sha256": sha,
            "model_version": served.version,
            "model_file_sha256": model_sha256,
            "log_odds": list(reading.log_odds),
            "prompt_tokens": reading.prompt_tokens,
            "cost_usd": reading.cost_usd,
        }

    with ThreadPoolExecutor(WORKERS) as pool, cache.open("a") as stream:
        for future in as_completed([pool.submit(one, *item) for item in chosen]):
            try:
                record = future.result()
            except ft.ScoreError as error:
                failure = failure or error
                continue
            stream.write(json.dumps(record) + "\n")
            stream.flush()
            got.append(record)
    if failure is not None:
        raise ValueError(
            f"Tinker scoring failed ({failure.code}). Readings already paid for are kept: "
            "fix the cause and retry with the same cache."
        )
    return got


def _model_header(served: ft.FineTunedModel) -> dict[str, Any]:
    provenance = PROVENANCE[served.version]
    return {
        "model_version": served.version,
        "kind": "fine_tuned",
        "base_model": served.base_model,
        "base_model_released": provenance["base_model_released"],
        "seeds": list(SEEDS),
        "aggregation": "mean_log_odds",
        "input_contract": js.STATE_VERSION,
        "prompt_tokens_cap": PROMPT_TOKENS,
        # No separate frontier reader: the fine-tuned model reads the PR itself.
        "reader": None,
        "target": {
            "definition_version": TARGET,
            "horizon_days": HORIZON_DAYS,
            "label_as_of": provenance["label_as_of"],
        },
        "threshold": {"probability": served.threshold, "source": provenance["threshold_source"]},
        "training_rows_sha256": provenance["training_rows_sha256"],
        "training_rows_merged_before": provenance["training_rows_merged_before"],
        "training_dataset_created_at": provenance["training_dataset_created_at"],
    }


def _row(row: dict[str, Any], got: ft.Reading, cut: bool, rank: int, threshold: float) -> dict:
    return {
        "pr_number": int(row["pr_number"]),
        "merge_sha": row["merge_sha"],
        "as_of": row["as_of"].strftime("%Y-%m-%dT%H:%M:%SZ"),
        "probability": got.probability,
        "flagged": bool(got.probability >= threshold),
        "within_repo_rank": rank,
        "model_answer_obtained": True,
        "text_cut": cut,
        "prompt_sha256": got.prompt_sha256,
    }


def score_repository_fine_tuned(
    *,
    repo: str,
    visibility: str,
    consent: Path | None,
    corpus: Path,
    model: Path,
    start: str,
    end: str,
    cache_dir: Path,
    out: Path,
    cap_usd: float,
    load: Callable[[Path, str], ft.FineTunedModel] = ft.load_manifest,
) -> bool:
    """Write scores and spend, returning whether every PR with text was scored."""
    if not REPO_PATTERN.fullmatch(repo) or "__" in repo.split("/")[0]:
        raise ValueError("Expected a GitHub owner/repository")
    consented = _consent(repo, visibility, consent)
    if not math.isfinite(cap_usd) or cap_usd < 0:
        raise ValueError("Cap must be finite and non-negative")
    lower, upper = _timestamp(start), _timestamp(end)
    if not lower < upper:
        raise ValueError("Expected the window start to precede its end")
    _manifest(model)  # a version without recorded provenance is refused before loading
    model_sha256 = file_sha256(model)
    served = load(model, model_sha256)
    digest = repo_digest(repo)
    if digest in served.training_repositories:
        raise TrainingOverlapError(
            "This repository was used in training and cannot be scored as unseen"
        )
    rows = _window_rows(corpus, repo, lower, upper, ())
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cache = cache_dir / f"{digest}.fine-tuned.jsonl"
    lock = cache.with_suffix(".lock")
    if out.resolve() in {model.resolve(), cache.resolve(), lock.resolve()}:
        raise ValueError("Scores output must have its own path")

    states, not_scored = _states(rows, corpus, repo, private=visibility == "private")
    prompts = []
    for row, state in states:
        prompt, cut = served.prompts.build_and_tell(state)
        prompts.append((row, prompt, cut, ft.prompt_sha256(prompt)))

    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        cached = _read_cache(cache, model_sha256)
        wanted = {sha: prompt for _, prompt, _, sha in prompts if sha not in cached}
        chosen, left_out = _choose(wanted, cap_usd)
        new = _ask(served, chosen, cache, model_sha256)
        cached.update({r["prompt_sha256"]: r for r in new})

        scored = [
            (row, ft.reading(prompt, cached[sha]["log_odds"]), cut)
            for row, prompt, cut, sha in prompts
            if sha in cached
        ]
        unresolved = len(prompts) - len(scored)
        window_usd = sum(cached[sha]["cost_usd"] for sha in {p[3] for p in prompts} & cached.keys())
        ranked = sorted(scored, key=lambda s: (-s[1].probability, s[0]["pr_number"]))
        header = {
            "schema_version": SCHEMA_VERSION,
            "repo": repo,
            "split": "leave-repo-out",
            "window": {"from": lower.isoformat(), "until": upper.isoformat()},
            "model": _model_header(served),
            "model_file_sha256": model_sha256,
            "training_repository_count": len(served.training_repositories),
            # Checked above against the manifest's list: this repo is not in it.
            "training_overlap": {"checked": True, "in_training": False},
            "visibility": visibility,
            "consent": consented,
            "complete": unresolved == 0,
            "unresolved_readings": unresolved,
            "not_scored": dict(sorted(not_scored.items())),
            "spend": {
                "cap_usd": cap_usd,
                "actual_usd": sum(r["cost_usd"] for r in new),
                "window_usd": window_usd,
                "pricing": "list",
                "usd_per_mtok": ft.USD_PER_MTOK,
                "rows_scored": len(scored),
                "usd_per_pr": window_usd / len(scored) if scored else 0.0,
                # What the cheapest missing reading costs: the report command runs another
                # pass only when what is left of its cap covers it.
                "reservation_usd_per_row": min((ft.cost_usd(p) for p in left_out), default=0.0),
            },
        }
        rows_out = [
            _row(row, got, cut, rank, served.threshold)
            for rank, (row, got, cut) in enumerate(ranked, start=1)
        ]
        write_artifact(out, {"header": header, "rows": rows_out})
    return unresolved == 0
