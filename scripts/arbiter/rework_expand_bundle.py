#!/usr/bin/env python3
"""Build the first expanded Rework Risk bundle from verified scans and legacy tokens."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.arbiter import outcome_learning_curve as learning
from scripts.arbiter import rework_retrain
from src.arbiter import outcome_model
from src.arbiter import outcome_remote as remote
from src.arbiter import outcome_scale as scale
from src.arbiter.rework_model import repo_digest


def additions(snapshot: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Sample first-time scans only. The frozen legacy bundle supplies its original rows."""
    rework_retrain.snapshot(snapshot, verify_files=True)
    provenance = rework_retrain.read_json(snapshot / "inputs-private.json")
    anchor_id = None
    if "windows" in provenance:
        anchor_id = provenance["windows"][0]["snapshot_id"]
        anchor = (snapshot / "corpus" / anchor_id).resolve().parent
        provenance = rework_retrain.read_json(anchor / "inputs-private.json")
    roles = {
        item["repo"]: item["role"] for item in provenance["plan"]["repos"] if not item["imported"]
    }
    train = pd.read_parquet(snapshot / f"{rework_retrain.TRAIN_VIEW}.parquet")
    held = pd.read_parquet(snapshot / f"{rework_retrain.EVAL_VIEW}.parquet")
    if set(train["repo"]) & set(held["repo"]):
        raise ValueError("An evaluation repo appears in the training view")
    if anchor_id is None:
        train = train[train["repo"].map(roles) == "training"]
        held = held[held["repo"].map(roles) == "held_out"]
    else:
        train = train[
            (train["corpus_window"] != anchor_id) | (train["repo"].map(roles) == "training")
        ]
        held = held[(held["corpus_window"] == anchor_id) & (held["repo"].map(roles) == "held_out")]
    if train.empty or held.empty:
        raise ValueError("Expansion requires both new training and new evaluation rows")
    train_sample = scale.sample(train, scale.TRAIN_NEGATIVES)
    held_sample = scale.sample(held, scale.EVAL_NEGATIVES)
    if anchor_id is not None:
        keys = ["repo", "pr_number"]
        train_sample = train_sample.merge(
            train[[*keys, "corpus_window"]], on=keys, validate="one_to_one"
        )
        held_sample = held_sample.assign(corpus_window=anchor_id)
    return train_sample, held_sample


def merged_indices(
    old: remote.Bundle, train: np.ndarray, score: np.ndarray
) -> tuple[list[dict], np.ndarray]:
    """Grow only the three pooled runs, preserving each original validation repo."""
    indices = []
    runs, offset = [], 0
    for seed in scale.SEEDS:
        legacy = next(run for run in old.manifest["runs"] if run["name"] == f"pooled-s{seed}")
        parts = {
            "train": np.concatenate((old.part(legacy, "train"), train)),
            "validate": old.part(legacy, "validate"),
            "score": np.concatenate((old.part(legacy, "score"), score)),
        }
        rng = np.random.default_rng(seed)
        rng.shuffle(parts["train"])
        run = {key: legacy[key] for key in ("name", "seed", "stage")}
        for name, rows in parts.items():
            run[name] = [offset, offset + len(rows)]
            indices.append(rows.astype(np.int32))
            offset += len(rows)
        runs.append(run)
    return runs, np.concatenate(indices)


def render(cache: Path, added: pd.DataFrame, old: remote.Bundle) -> list[np.ndarray]:
    """Render added prompts with the prior model's tokenizer and prompt budget."""
    renderer = learning.cookbook_renderer(old.manifest["prompt_tokens"])
    locations = {
        pair: i for i, pair in enumerate(zip(added["repo"], added["pr_number"].astype(int)))
    }
    prompts = [None] * len(added)
    for key, state in outcome_model.states(cache):
        if key not in locations:
            continue
        question = renderer.question(state)
        if (question.yes, question.no) != (old.manifest["yes"], old.manifest["no"]):
            raise ValueError("The prompt tokenizer differs from the legacy bundle")
        prompts[locations[key]] = question.tokens
    if any(prompt is None for prompt in prompts):
        raise ValueError("Some sampled inputs lack merge-time prompts")
    return prompts


def contributions(
    path: Path, renderer: learning.Renderer, held_out: set[str], old: remote.Bundle
) -> tuple[list[str], list[np.ndarray], np.ndarray, np.ndarray]:
    """Read the PRs that contributing repos let this run learn from (HOK-3646).

    ``src.arbiter.rework_contributions export`` wrote the file: text without secrets, labels and
    weights, sampled already. It holds training rows only, so a held-out repo is an error.
    """
    ids, prompts, labels, weights, repos = [], [], [], [], set()
    with path.open() as stream:
        for line in stream:
            row = json.loads(line)
            if row["schema"] != "rework-contribution/v1" or row["label_definition"] != "cr-0.2.0":
                raise ValueError("Unsupported contribution format")
            if row["repo_digest"] in held_out:
                raise ValueError("A held-out repo appears in the contributed rows")
            question = renderer.question(row["state"])
            if (question.yes, question.no) != (old.manifest["yes"], old.manifest["no"]):
                raise ValueError("The prompt tokenizer differs from the legacy bundle")
            ids.append(row["contribution_id"].replace("-", "")[:20])
            prompts.append(question.tokens)
            labels.append(row["label"])
            weights.append(row["weight"])
            repos.add(row["repo_digest"])
    # The served model's manifest must list these as training repos.
    path.with_name("contributed-repos.json").write_text(json.dumps(sorted(repos)))
    return ids, prompts, np.array(labels, old.labels.dtype), np.array(weights, old.weights.dtype)


def build(snapshot: Path, baseline: Path, run: Path, contributed: Path | None = None) -> dict:
    """Keep the old weighted examples and add verified, weighted examples from new repos."""
    train, held = additions(snapshot)
    added = pd.concat([train, held], ignore_index=True)
    old = remote.Bundle(baseline)
    run.mkdir(parents=True, exist_ok=True, mode=0o700)
    cache = run / "states.jsonl"
    corpus = snapshot / "corpus"
    groups = added.groupby("corpus_window") if "corpus_window" in added else [(None, added)]
    missing = sum(
        outcome_model.build_states(rows, corpus / window if window else corpus, cache, workers=2)
        for window, rows in groups
    )
    if missing:
        raise ValueError("Some eligible sampled PRs could not reconstruct merge-time state")
    current_ids = learning.row_ids(added, run)
    extra = ([], [], np.zeros(0, old.labels.dtype), np.zeros(0, old.weights.dtype))
    if contributed is not None:
        view = pd.read_parquet(snapshot / f"{rework_retrain.EVAL_VIEW}.parquet", columns=["repo"])
        held_out = {repo_digest(repo) for repo in view["repo"].unique()}
        renderer = learning.cookbook_renderer(old.manifest["prompt_tokens"])
        extra = contributions(contributed, renderer, held_out, old)
    ids = np.concatenate((old.ids, np.array(current_ids), np.array(extra[0], old.ids.dtype)))
    if len(np.unique(ids)) != len(ids):
        raise ValueError("Duplicate sample identity across training inputs")
    prompts = [old.prompt(index).tokens for index in range(len(old.ids))]
    prompts.extend(render(cache, added, old))
    prompts.extend(extra[1])
    first = len(old.ids)
    score = np.arange(first + len(train), first + len(added))
    # Contributed rows come last, are trained on, and are never scored.
    learned = np.concatenate(
        (np.arange(first, first + len(train)), np.arange(first + len(added), len(ids)))
    )
    runs, indices = merged_indices(old, learned, score)
    with tempfile.TemporaryDirectory(dir=run) as temporary:
        bundle = Path(temporary) / "bundle"
        bundle.mkdir(mode=0o700)
        remote.save_tokens(bundle, "question", prompts)
        np.save(bundle / "ids.npy", ids)
        np.save(
            bundle / "labels.npy", np.concatenate((old.labels, added["label"].to_numpy(), extra[2]))
        )
        np.save(
            bundle / "weights.npy",
            np.concatenate((old.weights, added["weight"].to_numpy(), extra[3])),
        )
        np.save(bundle / "indices.npy", indices)
        (bundle / "manifest.json").write_text(json.dumps({**old.manifest, "runs": runs}))
        shutil.copy(remote.__file__, bundle / "outcome_remote.py")
        held.assign(id=current_ids[len(train) :]).to_parquet(bundle / "new-heldout-private.parquet")
        bundle.rename(run / "bundle")
    return {
        "old_sample_rows": len(old.ids),
        "added_train_rows": len(train),
        "added_heldout_rows": len(held),
        "contributed_train_rows": len(extra[0]),
        "training_runs": len(runs),
    }


def main() -> None:
    """Prepare the expanded bundle without starting a Tinker run."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "baseline", "run"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--contributed", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    print(json.dumps(build(args.snapshot.resolve(), args.baseline, args.run, args.contributed)))  # noqa: T201


if __name__ == "__main__":
    main()
