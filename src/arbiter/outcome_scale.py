# ruff: noqa: ANN101 - self needs no annotation
"""Data and design of the 200-repo outcome-model run (HOK-3625).

The plan is ``docs/arbiter/hok-3625-outcome-model-200-repo-plan.md``; every choice in it is
fixed here. The model and its training are HOK-3555's (``outcome_model``, ``outcome_remote``).
What differs is the data:

- **Training repos** come from the pinned HOK-3612 snapshot. The main curve trains on 25%, 50%
  and 100% of them.
- **Held-out repos** are the snapshot's sealed evaluation view. Nothing trains on them.
- **The pooled model** adds HOK-3555's sources (the HOK-3028 development rows and the spent
  sealed slice) to every training repo. A PR in both the snapshot and a pooled source is kept
  once, as the snapshot's row.

The state cache holds PR text and names repos: it stays in an owner-only directory outside
git. Nothing here prints a repo or a PR.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from src.arbiter import outcome_model as om
from src.arbiter import rework_risk_v2_arm as v2

PRIVATE = "~/.hokusai-private/hok-3625"
SNAPSHOT = "~/hokusai-data/hok-3612-rollout-eligibility/snapshots/hok-3612-315f4f0c922f"
SNAPSHOT_ID = "hok-3612-315f4f0c922f"
TRAIN_VIEW, EVAL_VIEW = "primary-train", "holdout-evaluation-private"

PERCENTS = (25, 50, 100)
SEEDS = (0, 1, 2)
# Every positive is kept. Negatives are kept by arm 3's hash order (``v2.sample_order``), so
# the held-out 10% holds the 2.5% that HOK-3555 used, and a row is in or out by identity.
TRAIN_NEGATIVES = v2.NEGATIVE_FRACTION
EVAL_NEGATIVES = 0.10
VALIDATION_POSITIVES = om.VALIDATION_POSITIVES
VALIDATION_ROWS = om.VALIDATION_ROWS
PROMPT_TOKENS = 16_000
MIN_POSITIVES = 10  # a repo counts toward capture with at least this many sampled positives

# A row's role. Only ``eval`` rows are scored; ``pooled`` rows train the pooled model only.
TRAIN, EVAL, POOLED = "train", "eval", "pooled"
BASE = "base"
KEY = ["repo", "pr_number"]
COLUMNS = ["repo", "pr_number", "merge_sha", "as_of", "label"]


def _hash(*parts: object) -> str:
    text = "\x00".join(["hok-3625", *map(str, parts)])
    return hashlib.sha256(text.encode()).hexdigest()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


# --------------------------------------------------------------------------- rows


def snapshot_view(folder: str | Path, view: str) -> pd.DataFrame:
    """Return one view of the pinned snapshot, after checking it is the file HOK-3612 handed over.

    Rows are primary, with dependency bots removed; other bots are removed here as well.
    """
    folder = Path(folder).expanduser()
    handoff = json.loads((folder / "handoff.json").read_text())
    if handoff["snapshot_id"] != SNAPSHOT_ID:
        raise ValueError(f"Expected snapshot {SNAPSHOT_ID}, found {handoff['snapshot_id']}")
    entry = handoff["views"][view]
    path = folder / entry["file"]
    if _sha256(path) != entry["sha256"]:
        raise ValueError(f"{entry['file']} is not the file the snapshot handed over")
    rows = pd.read_parquet(path)
    if len(rows) != entry["rows"] or int(rows["label"].sum()) != entry["positive"]:
        raise ValueError(f"{entry['file']} does not hold the handed-over counts")
    return om._without_bots(rows)


def without(rows: pd.DataFrame, present: pd.DataFrame) -> pd.DataFrame:
    """Return ``rows`` less the PRs that ``present`` already holds, matched on repo and number."""
    have = set(zip(present["repo"], present["pr_number"].astype(int), strict=True))
    keys = zip(rows["repo"], rows["pr_number"].astype(int), strict=True)
    keep = np.array([k not in have for k in keys], dtype=bool)
    return rows[keep].reset_index(drop=True)


def sample(rows: pd.DataFrame, fraction: float) -> pd.DataFrame:
    """Return every positive and the negatives below ``fraction`` in arm 3's hash order.

    ``weight`` makes a sampled negative stand for its repo's other negatives.
    """
    order = v2.sample_order(rows["repo"], rows["pr_number"])
    chosen = np.flatnonzero((rows["label"].to_numpy() == 1) | (order < fraction))
    out = rows.iloc[chosen][COLUMNS].copy()
    out["weight"] = v2.sample_weights(rows, chosen)
    out["as_of"] = out["as_of"].dt.as_unit("ns")  # or sources would not join as dates
    return out.reset_index(drop=True)


@dataclass(frozen=True)
class Sources:
    """Every population the run reads, before sampling."""

    train: pd.DataFrame
    held: pd.DataFrame
    pooled: Mapping[str, pd.DataFrame]  # name: rows that only the pooled model trains on


def assemble(sources: Sources) -> pd.DataFrame:
    """Return the run's rows: sampled, deduplicated, with ``role`` and ``source``.

    Raises if a held-out repo appears in any training source.
    """
    trained = set(sources.train["repo"])
    for rows in sources.pooled.values():
        trained |= set(rows["repo"])
    if trained & set(sources.held["repo"]):
        raise ValueError("A held-out repo appears in a training source")
    parts = [
        sample(sources.train, TRAIN_NEGATIVES).assign(role=TRAIN, source="hok-3612"),
        sample(sources.held, EVAL_NEGATIVES).assign(role=EVAL, source="hok-3612"),
    ]
    seen = sources.train
    for name, rows in sources.pooled.items():
        rows = without(rows, seen)  # a PR in the snapshot keeps the snapshot's row
        parts.append(sample(rows, TRAIN_NEGATIVES).assign(role=POOLED, source=name))
        seen = pd.concat([seen[KEY], rows[KEY]], ignore_index=True)
    out = pd.concat(parts, ignore_index=True)
    key = [_hash("row", r, int(n)) for r, n in zip(out["repo"], out["pr_number"], strict=True)]
    # Never ``v2.sample_order``: it chose the negatives, so it sorts nearly all of them first.
    return out.assign(_key=key).sort_values("_key").drop(columns="_key").reset_index(drop=True)


# --------------------------------------------------------------------------- the runs


def validation(rows: pd.DataFrame, seed: int) -> tuple[str, list[str]]:
    """Return a seed's validation repo and its other training repos, in the seed's hash order.

    The validation repo is the first with 100 to 1,000 positives. It is never trained on.
    """
    train = rows[rows["role"] == TRAIN]
    positives = train.groupby("repo")["label"].sum()
    order = sorted(positives.index, key=lambda r: _hash("size", seed, r))
    low, high = VALIDATION_POSITIVES
    held = next(r for r in order if low <= positives[r] <= high)
    return held, [r for r in order if r != held]


def all_runs(rows: pd.DataFrame) -> list[om.Run]:
    """Return every run in the order they happen: the untrained model, then seed by seed.

    Within a seed: the main curve at 25%, 50% and 100%, then the pooled model. All four share
    the seed's validation repo, which none of them trains on, from any source.
    """
    role, repo = rows["role"].to_numpy(), rows["repo"].to_numpy()
    scored = np.flatnonzero(role == EVAL)
    runs = [om.Run(BASE, "base", scored)]
    for seed in SEEDS:
        held, order = validation(rows, seed)
        validate = np.flatnonzero((role == TRAIN) & (repo == held))[:VALIDATION_ROWS]
        at = {"seed": seed, "validate": validate, "score": scored}
        for percent in PERCENTS:
            chosen = order[: len(order) * percent // 100]
            train = np.flatnonzero((role == TRAIN) & np.isin(repo, chosen))
            runs.append(
                om.Run(f"p{percent:03d}-s{seed}", "repos", percent=percent, train=train, **at)
            )
        pooled = np.flatnonzero(np.isin(role, (TRAIN, POOLED)) & (repo != held))
        runs.append(om.Run(f"pooled-s{seed}", "pooled", train=pooled, **at))
    return runs


def counted_repos(rows: pd.DataFrame) -> list[str]:
    """Return the scored repos with at least ``MIN_POSITIVES`` sampled positives."""
    positives = rows[rows["role"] == EVAL].groupby("repo")["label"].sum()
    return sorted(positives[positives >= MIN_POSITIVES].index)


def counts(rows: pd.DataFrame, runs: Sequence[om.Run]) -> dict[str, object]:
    """Return pooled counts of the rows and of each kind of run. Never a repo."""
    by_role = {
        f"{role}/{source}": {
            "repos": int(g["repo"].nunique()),
            "rows": len(g),
            "positives": int(g["label"].sum()),
        }
        for (role, source), g in rows.groupby(["role", "source"])
    }
    trained = {}
    for run in runs:
        if not len(run.train):
            continue
        key = f"{run.stage} {run.percent}%" if run.stage == "repos" else run.stage
        part = rows.iloc[run.train]
        trained.setdefault(key, []).append(
            (part["repo"].nunique(), len(part), int(part["label"].sum()))
        )
    sizes = {
        k: {n: [int(min(c)), int(np.mean(c)), int(max(c))] for n, c in zip(
            ("repos", "rows", "positives"), zip(*v, strict=True), strict=True)}
        for k, v in trained.items()
    }  # fmt: skip
    return {
        "rows": by_role,
        "runs": len(runs),
        "training_sets_least_mean_most": sizes,
        "counted_eval_repos": len(counted_repos(rows)),
    }
