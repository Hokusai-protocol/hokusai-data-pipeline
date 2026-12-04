# ruff: noqa: ANN101 - self needs no annotation
"""Data and design of the outcome-trained text model experiment (HOK-3555).

A small open-weights model is trained on merge-time PR text and ``cr-0.2.0``
outcomes, at several data sizes, to see whether top-decile capture rises with data.
The plan is ``docs/arbiter/outcome-model-learning-curve-plan.md``; every choice in it
is fixed here.

Evaluation rows are the ones the frontier reader answered for ``rework-risk/0.2.0``:
every primary positive and a hashed share of the negatives. The repos of the spent
sealed slice add training rows and are never scored.

The state cache holds PR text and names repos: it stays in an owner-only directory
outside git. Nothing here prints a repo.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.arbiter import gate
from src.arbiter import jev_state as js
from src.arbiter import llm_arm as la
from src.arbiter import rework_risk_v2_arm as v2
from src.arbiter.outcome_remote import append_jsonl, read_jsonl
from src.arbiter.rework_dataset import DEFAULT_PROVENANCE_WEIGHTS, load_repo_rows, read_slice

PRIVATE = "~/.hokusai-private/hok-3555"
FOLDS = 3
PERCENTS = (25, 50, 100)
SEEDS = (0, 1, 2)
# One training repo stops the training; it is neither the smallest nor the largest kind.
VALIDATION_POSITIVES = (100, 1000)
VALIDATION_ROWS = 256
BASE_CAPPED, BASE_READER = "base-capped", "base-reader"
OWN_HISTORY_POSITIVES = 50  # N: the fewest training positives a repo needs for item 7
LABEL_WINDOW = pd.Timedelta(days=gate.PRIMARY_HORIZON)

QUESTION = (
    "The text above describes one merged pull request as it stood when it merged. Project "
    "names, links, issue numbers and people's names were removed. Within 30 days of merging, "
    "was the change reverted, or did a later change explicitly repair something it broke?"
)
CHOICES = (
    ("yes", "reverted or explicitly repaired within 30 days"),
    ("no", "neither happened within 30 days"),
)


def _hash(*parts: Any) -> str:
    text = "\x00".join(["hok-3555", *map(str, parts)])
    return hashlib.sha256(text.encode()).hexdigest()


# --------------------------------------------------------------------------- rows


def _without_bots(rows: pd.DataFrame) -> pd.DataFrame:
    keep = ~rows[gate.DEPENDENCY_BOT_COLUMN].fillna(False).astype(bool)
    keep &= rows[la.BOT_COLUMN] != True  # noqa: E712 - None means unknown
    return rows[keep].reset_index(drop=True)


def primary_rows(dev_rows: Path) -> pd.DataFrame:
    """Return the cached development rows without dependency and other bots."""
    return _without_bots(pd.read_parquet(dev_rows))


def extra_rows(corpus_root: Path, slice_file: Path, like: pd.DataFrame) -> pd.DataFrame:
    """Return the spent slice's primary rows, merged no later than the rows of ``like``.

    They may only be trained on. The slice file is read here and never echoed.
    """
    sealed, _ = read_slice(slice_file)
    if sealed & set(like["repo"]):
        raise ValueError("The development rows hold a sealed repo")
    rows = load_repo_rows(
        sorted(sealed),
        features_root=corpus_root,
        labels_root=corpus_root,
        target_definition=gate.GATE_TARGET_DEFINITION,
        horizon_days=gate.PRIMARY_HORIZON,
        columns=(la.BOT_COLUMN, gate.DEPENDENCY_BOT_COLUMN),
        weights=dict(DEFAULT_PROVENANCE_WEIGHTS),
    ).rows
    return _without_bots(rows[rows["as_of"] <= like["as_of"].max()].reset_index(drop=True))


def _fold_order(repos: Iterable[str]) -> list[str]:
    return sorted(set(repos), key=lambda r: _hash("fold", r))


def sample_rows(dev: pd.DataFrame, extra: pd.DataFrame | None = None) -> pd.DataFrame:
    """Return the experiment's rows: the development repos' first, then the training-only ones.

    ``weight`` makes a sampled negative stand for its repo's other negatives, as in
    ``rework-risk/0.2.0``. ``position`` is the row's place in its source frame. The
    development repos are dealt into folds in hash order; a training-only repo has fold -1.
    """
    parts = []
    for rows in (dev, extra):
        if rows is None:
            continue
        sample = v2.training_sample(rows)
        out = rows.iloc[sample][["repo", "pr_number", "merge_sha", "as_of", "label"]].copy()
        out["weight"] = v2.sample_weights(rows, sample)
        out["position"] = sample
        out["as_of"] = out["as_of"].dt.as_unit("ns")  # or the parts would not join as dates
        # Never ``v2.sample_order``: it chose the negatives, so it sorts nearly all of them first.
        out["_key"] = [
            _hash("row", r, int(n)) for r, n in zip(out.repo, out.pr_number, strict=True)
        ]
        parts.append(out.sort_values("_key").drop(columns="_key"))
    folds = {repo: i % FOLDS for i, repo in enumerate(_fold_order(dev["repo"]))}
    sample = pd.concat(parts, ignore_index=True)
    return sample.assign(fold=sample["repo"].map(folds).fillna(-1).astype(int))


# --------------------------------------------------------------------------- the runs


def _empty() -> np.ndarray:
    return np.array([], dtype=np.int64)


@dataclass(frozen=True)
class Run:
    """One model to train and score, as row numbers of the sample.

    ``stage`` is ``repos`` (the main curve), ``base`` (the untrained model), ``own`` (a
    repo's own history) or ``rows`` (the secondary curve). The last two are deferred.
    """

    name: str
    stage: str
    score: np.ndarray
    percent: int = 100
    seed: int = 0
    train: np.ndarray = field(default_factory=_empty)
    validate: np.ndarray = field(default_factory=_empty)


def own_history(sample: pd.DataFrame, repo: str) -> tuple[np.ndarray, np.ndarray] | None:
    """Return a repo's earlier rows to train on and its later rows to score, or None.

    The repo is cut where half of its positives have merged. An earlier row counts only
    if its 30 days had passed by then. None means too few earlier positives.
    """
    rows = sample[sample["repo"] == repo]
    cut = rows.loc[rows["label"] == 1, "as_of"].median()
    earlier = rows[rows["as_of"] + LABEL_WINDOW <= cut].sort_values("as_of", kind="stable")
    if earlier["label"].sum() < OWN_HISTORY_POSITIVES:
        return None
    return earlier.index.to_numpy(), rows.index[rows["as_of"] >= cut].to_numpy()


def _pool(sample: pd.DataFrame, fold: int, seed: int) -> tuple[np.ndarray, list[str]]:
    """Return a fold's validation rows and its training repos, in the seed's hash order."""
    others = sample[sample["fold"] != fold]
    positives = others.groupby("repo")["label"].sum()
    order = sorted(positives.index, key=lambda r: _hash("size", seed, r))
    low, high = VALIDATION_POSITIVES
    held = next(r for r in order if low <= positives[r] <= high)
    validate = others.index[others["repo"] == held].to_numpy()[:VALIDATION_ROWS]
    return validate, [r for r in order if r != held]


def all_runs(sample: pd.DataFrame) -> list[Run]:
    """Return every run in the order they happen, so a stop leaves whole curves."""
    folds = range(sample["fold"].max() + 1)
    held = {f: np.flatnonzero(sample["fold"] == f) for f in folds}
    scored = np.flatnonzero(sample["fold"] >= 0)
    # The names differ from the first bundle's, whose prompts were not capped. Only its
    # finished ``base-reader`` answers, to the llm-snap/0.1.0 prompt, are still used.
    runs = [Run(BASE_CAPPED, "base", scored), Run(BASE_READER, "base", scored)]
    later = []
    for seed in SEEDS:
        for fold in folds:
            validate, repos = _pool(sample, fold, seed)
            at = {"seed": seed, "validate": validate, "score": held[fold]}
            for percent in PERCENTS:
                chosen = repos[: len(repos) * percent // 100]
                train = np.flatnonzero(sample["repo"].isin(chosen))
                name = f"fold{fold}-p{percent:03d}-s{seed}"
                runs.append(Run(name, "repos", percent=percent, train=train, **at))
            # The last training set holds every training repo: now take shares of its rows.
            keys = [
                _hash("rows", seed, *k) for k in sample.loc[train, ["repo", "pr_number"]].values
            ]
            by_hash = train[np.argsort(keys)]
            for percent in PERCENTS[:-1]:
                part = by_hash[: len(by_hash) * percent // 100]
                name = f"rows{fold}-p{percent:03d}-s{seed}"
                later.append(Run(name, "rows", percent=percent, train=part, **at))
    for seed in SEEDS:
        for i, repo in enumerate(_fold_order(sample.loc[scored, "repo"])):
            split = own_history(sample, repo)
            if split is not None:
                earlier, score = split
                cut = len(earlier) * 4 // 5  # the latest fifth decides when to stop
                name = f"own{i:02d}-s{seed}"
                parts = {"train": earlier[:cut], "validate": earlier[cut:][-VALIDATION_ROWS:]}
                runs.append(Run(name, "own", score, seed=seed, **parts))
    return runs + later


# --------------------------------------------------------------------------- text


def render_change(state: Mapping[str, Any]) -> str:
    """Write the merge-time state as plain text. Same content as the frontier reader's JSON."""
    change = state["change"]
    files = [
        f"{f['path']} ({f['status']}, {f['kind']}, {f['size']}, diff {f['diff']})"
        for f in change["files"]
    ]
    if change.get("more_files_not_listed"):
        files.append("[more files are not listed]")
    diff = change["diff"] or "[none shown]"
    if change.get("diff_is_partial"):
        diff += "\n[the diff is shown in part]"
    unknown = "[unknown]"
    title = unknown if change["title"] is None else change["title"]
    body = unknown if change["description"] is None else change["description"]
    return "\n\n".join(
        [
            f"Title: {title}",
            f"Description:\n{body}",
            "Files:\n" + "\n".join(files),
            f"Diff:\n{diff}",
        ]
    )


def private_dir(path: str | Path = PRIVATE) -> Path:
    """Create the owner-only output directory and return it."""
    out = Path(path).expanduser()
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    out.chmod(0o700)
    return out


def build_states(sample: pd.DataFrame, corpus_root: Path, cache: Path, *, workers: int = 8) -> int:
    """Write the merge-time state of every row not yet cached. Returns how many have none."""
    done = {(r["repo"], r["pr_number"]) for r in read_jsonl(cache)}
    keys = list(zip(sample["repo"], sample["pr_number"].astype(int), strict=True))
    items = la.work_items(sample[[k not in done for k in keys]], corpus_root)

    def build(item: tuple[Mapping[str, Any], str]) -> dict[str, Any] | None:
        row, base_sha = item
        try:
            built = js.state_for_row(
                corpus_root=corpus_root,
                repo=row["repo"],
                pr_number=int(row["pr_number"]),
                base_sha=base_sha,
                merge_sha=row["merge_sha"],
                as_of=row["as_of"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
        except js.StateUnavailableError:
            return None
        return {"repo": row["repo"], "pr_number": int(row["pr_number"]), "state": built.state}

    with ThreadPoolExecutor(workers) as pool:
        for start in range(0, len(items), 200):
            built = [b for b in pool.map(build, items[start : start + 200]) if b is not None]
            append_jsonl(cache, built)
            done |= {(b["repo"], b["pr_number"]) for b in built}
    return sum(k not in done for k in keys)


def states(cache: Path) -> Iterator[tuple[tuple[str, int], dict[str, Any]]]:
    """Yield each cached row's key and state, one at a time: all of them are large."""
    with open(cache) as f:
        for line in f:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue  # a crash cut the line short; build_states wrote the row again
            yield (record["repo"], record["pr_number"]), record["state"]
