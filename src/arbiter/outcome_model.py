# ruff: noqa: ANN101 - self needs no annotation
"""Data and design of the outcome-trained text model experiment (HOK-3555).

A small open-weights model is trained on merge-time PR text and ``cr-0.2.0``
outcomes, at three data sizes, to see whether top-decile capture rises with data.
The plan, with every choice fixed here, is
``docs/arbiter/outcome-model-learning-curve-plan.md``.

Rows are the ones the frontier reader answered for ``rework-risk/0.2.0``: every
primary positive and a hashed share of the negatives. The text is the
``jev-state`` merge-time state that reader saw, written as plain text. The text
cache holds raw PR text and names repos: it stays in an owner-only directory
outside git. Nothing here prints a repo.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from src.arbiter import gate
from src.arbiter import jev_state as js
from src.arbiter import llm_arm as la
from src.arbiter import rework_risk_v2_arm as v2

PRIVATE = "~/.hokusai-private/hok-3555"
FOLDS = 3
PERCENTS = (25, 50, 100)
SEEDS = (0, 1, 2)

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


# --------------------------------------------------------------------------- folds and subsets


def assign_folds(repos: Iterable[str], folds: int = FOLDS) -> dict[str, int]:
    """Deal the repos into folds in hash order, so every fold holds the same number (±1)."""
    ordered = sorted(set(repos), key=lambda r: _hash("fold", r))
    return {repo: i % folds for i, repo in enumerate(ordered)}


def training_repos(folds: Mapping[str, int], fold: int, percent: int, seed: int) -> list[str]:
    """Return the repos a run trains on: a prefix of the fold's hash order, so sizes nest.

    The order also depends on the seed, so one unusual small subset cannot decide the curve.
    """
    others = sorted(
        (r for r, f in folds.items() if f != fold), key=lambda r: _hash("size", seed, r)
    )
    return others[: math.ceil(len(others) * percent / 100)]


@dataclass(frozen=True)
class Run:
    """One trained model: a held-out fold, a share of the training repos and a seed."""

    fold: int
    percent: int
    seed: int

    @property
    def name(self) -> str:
        return f"f{self.fold}-p{self.percent:03d}-s{self.seed}"


def all_runs() -> list[Run]:
    """Return every run of the plan, one seed at a time so a stop leaves whole curves."""
    return [Run(f, p, s) for s in SEEDS for f in range(FOLDS) for p in PERCENTS]


# --------------------------------------------------------------------------- rows


def primary_rows(dev_rows: Path) -> pd.DataFrame:
    """Return the cached development rows without dependency and other bots."""
    rows = pd.read_parquet(dev_rows)
    keep = ~rows[gate.DEPENDENCY_BOT_COLUMN].fillna(False).astype(bool)
    keep &= rows[la.BOT_COLUMN] != True  # noqa: E712 - None means unknown
    return rows[keep].reset_index(drop=True)


def sample_rows(rows: pd.DataFrame) -> pd.DataFrame:
    """Return the experiment's rows, in a fixed order that depends on neither label nor sample.

    ``weight`` makes a sampled negative stand for its repo's other negatives, as in
    ``rework-risk/0.2.0``. ``position`` is the row's place in ``rows``.
    """
    sample = v2.training_sample(rows)
    out = rows.iloc[sample][["repo", "pr_number", "merge_sha", "as_of", "label"]].copy()
    out["weight"] = v2.sample_weights(rows, sample)
    out["position"] = sample
    out["fold"] = out["repo"].map(assign_folds(rows["repo"]))
    # Never ``v2.sample_order``: it chose the negatives, so it sorts nearly all of them first.
    key = [_hash("row", r, int(n)) for r, n in zip(out["repo"], out["pr_number"], strict=True)]
    return out.assign(_key=key).sort_values("_key").drop(columns="_key").reset_index(drop=True)


def training_rows(sample: pd.DataFrame, run: Run) -> pd.DataFrame:
    """Return a run's training rows in its own seeded order, weights scaled to mean 1."""
    folds = dict(zip(sample["repo"], sample["fold"], strict=True))
    rows = sample[sample["repo"].isin(training_repos(folds, run.fold, run.percent, run.seed))]
    rows = rows.sample(frac=1.0, random_state=run.seed)
    return rows.assign(weight=rows["weight"] / rows["weight"].mean()).reset_index(drop=True)


def held_out_rows(sample: pd.DataFrame, run: Run) -> pd.DataFrame:
    """Return the rows a run scores: the fold it never trained on."""
    return sample[sample["fold"] == run.fold].reset_index(drop=True)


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


def append_jsonl(path: Path, records: Sequence[Mapping[str, Any]]) -> None:
    """Append records to an owner-only file and flush them to disk."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in records)
        f.flush()
        os.fsync(f.fileno())


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Return a file's records, without a line that a crash cut short."""
    records = []
    if path.exists():
        with open(path) as f:
            for line in f:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return records


def text_cache(private: Path, diff_budget: int) -> Path:
    """Return the text cache for a diff budget. The frontier reader's budget is the default one."""
    return private / f"texts-{diff_budget}.jsonl"


def build_texts(
    sample: pd.DataFrame,
    corpus_root: Path,
    cache: Path,
    *,
    diff_budget: int = js.DIFF_BUDGET_CHARS,
    workers: int = 8,
) -> int:
    """Write the text of every row not yet in ``cache``. Returns how many have no state."""
    done = {(r["repo"], r["pr_number"]) for r in read_jsonl(cache)}
    todo = [
        k not in done for k in zip(sample["repo"], sample["pr_number"].astype(int), strict=True)
    ]
    items = la.work_items(sample[todo], corpus_root)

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
                diff_budget=diff_budget,
            )
        except js.StateUnavailableError:
            return None
        return {
            "repo": row["repo"],
            "pr_number": int(row["pr_number"]),
            "state_sha256": built.meta["state_sha256"],
            "text": render_change(built.state),
        }

    with ThreadPoolExecutor(workers) as pool:
        for start in range(0, len(items), 200):
            built = list(pool.map(build, items[start : start + 200]))
            append_jsonl(cache, [b for b in built if b is not None])
    return len(sample) - len({(r["repo"], r["pr_number"]) for r in read_jsonl(cache)})


def add_texts(sample: pd.DataFrame, cache: Path) -> pd.DataFrame:
    """Join the cached text. Every row must have one: a missing row would change the sample."""
    texts = {(r["repo"], r["pr_number"]): r["text"] for r in read_jsonl(cache)}
    keys = zip(sample["repo"], sample["pr_number"].astype(int), strict=True)
    joined = sample.assign(text=[texts.get(k) for k in keys])
    missing = int(joined["text"].isna().sum())
    if missing:
        raise ValueError(f"{missing} rows have no cached text; run the prepare command")
    return joined
