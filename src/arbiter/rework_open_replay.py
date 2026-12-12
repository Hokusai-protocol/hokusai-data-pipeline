# ruff: noqa: ANN101 - self needs no annotation
"""Replay open-PR scoring on merged PRs with mature outcomes (HOK-2824).

The live route (HOK-3643) scores an open PR at its current head. The model was fitted
on rows computed at merge. This module rebuilds, for a merged PR, the row the live
route would have built while the PR was still open, so its calibration can be checked
against outcomes that have already matured.

Two score points per PR:

* ``final_head`` - when the PR's final head was committed. This is the last point at
  which the live route would rescore before merge. Reviews, approvals, labels and text
  edits after it are not visible. The commit time is earlier than or equal to the push,
  so this errs toward showing the model less, not more.
* ``pre_merge`` - one second before the merge: everything except the merge itself.

Both points use the live route's open-PR treatment: a single member commit, not
batched, no landing message, and the history counted from the default branch as it
stood at the score time. The diff is the merge diff: for a squash merge it is the
final head's net change, and most squashed heads are not in the local clones.

Rows hold PR identities and numbers only. Never log repository names or PR text.
"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.arbiter import llm_arm as la
from src.arbiter import rework_dataset as dataset
from src.arbiter import rework_risk_v2_arm as v2
from src.arbiter.rework_live import features as rf

POINTS = ("final_head", "pre_merge")
EVAL_NEGATIVES = 0.10  # HOK-3625's held-out share, so its paid readings cover every row
GRAPHQL_BATCH = 40

# Why a point has no row. Abstentions are the model's; errors are ours.
ABSTAIN_EMPTY_DIFF = "empty_diff"
ERROR_NO_RECORD = "no_pr_record"
ERROR_NO_EVIDENCE = "no_evidence"
ERROR_DIFF = "diff_unavailable"
ERROR_HEAD_TIME = "head_time_unknown"


def _iso(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


# --------------------------------------------------------------------------- sample


def holdout_sample(rows: pd.DataFrame, fraction: float = EVAL_NEGATIVES) -> pd.DataFrame:
    """Every positive and the negatives below ``fraction`` in arm 3's hash order.

    The same rule and weights as HOK-3625's held-out sample, so the paid merge-time
    readings it recorded cover every sampled row. ``weight`` makes a sampled negative
    stand for its repo's other negatives.
    """
    rows = rows.reset_index(drop=True)
    order = v2.sample_order(rows["repo"], rows["pr_number"])
    chosen = np.flatnonzero((rows["label"].to_numpy() == 1) | (order < fraction))
    out = rows.iloc[chosen].copy()
    out["weight"] = v2.sample_weights(rows, chosen)
    return out.reset_index(drop=True)


# --------------------------------------------------------------------------- score times


def score_times(created_at: str, merged_at: str, head_committed_at: str | None) -> dict[str, str]:
    """Return each point's ``as_of``, always after creation and before the merge."""
    merged = _parse(merged_at)
    created = _parse(created_at)
    last = merged - timedelta(seconds=1)
    times = {"pre_merge": _iso(max(last, created))}
    if head_committed_at is not None:
        head = min(max(_parse(head_committed_at), created), last)
        times["final_head"] = _iso(head)
    return times


Runner = Callable[[str], Mapping[str, Any]]


def gh_graphql(query: str) -> Mapping[str, Any]:
    """Run a GraphQL query with the ``gh`` CLI's own credentials."""
    argv = ["gh", "api", "graphql", "-f", f"query={query}"]
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        argv,  # noqa: S603, S607 - fixed argv, gh from PATH
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if done.returncode != 0:
        # gh's message names the failure (rate limit, auth). It never holds PR text.
        raise RuntimeError(f"GitHub GraphQL failed: {done.stderr.strip()[:300]}")
    return json.loads(done.stdout)


def head_commit_times(
    repo: str, numbers: Sequence[int], run: Runner = gh_graphql
) -> dict[int, dict[str, str | None]]:
    """Return each PR's final head commit: its oid and committed time, from GitHub."""
    owner, name = repo.split("/", 1)
    found: dict[int, dict[str, str | None]] = {}
    for start in range(0, len(numbers), GRAPHQL_BATCH):
        chunk = [int(n) for n in numbers[start : start + GRAPHQL_BATCH]]
        fields = " ".join(
            f"p{n}: pullRequest(number: {n}) "
            "{ commits(last: 1) { nodes { commit { oid committedDate } } } }"
            for n in chunk
        )
        query = (
            f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
            f"{{ {fields} }} }}"
        )
        data = (run(query).get("data") or {}).get("repository") or {}
        for n in chunk:
            nodes = ((data.get(f"p{n}") or {}).get("commits") or {}).get("nodes") or []
            commit = (nodes[0] or {}).get("commit") if nodes else None
            found[n] = {
                "oid": (commit or {}).get("oid"),
                "committed_at": (commit or {}).get("committedDate"),
            }
    return found


# --------------------------------------------------------------------------- corpus repo


def _batch_items(directory: Path) -> dict[int, Any]:
    items: dict[int, Any] = {}
    if not directory.is_dir():
        return items
    for path in directory.glob("*.json.gz"):
        with gzip.open(path, "rt") as f:
            for item in json.load(f)["items"]:
                items[item["pr_number"]] = item["value"]
    return items


def load_evidence(repo_dir: Path) -> dict[int, rf.PrEvidence]:
    """Load the captured evidence and timeline of every PR in a corpus repo."""
    evidence = _batch_items(repo_dir / "feature-evidence" / "evidence")
    timeline = _batch_items(repo_dir / "feature-evidence" / "timeline")
    out: dict[int, rf.PrEvidence] = {}
    for number, value in evidence.items():
        events = timeline.get(number)
        if not value or not events:
            continue
        out[number] = rf.PrEvidence.from_capture(
            {
                **value,
                "dismissals": events.get("dismissals") or [],
                "label_events": events.get("label_events") or [],
                "renames": events.get("renames") or [],
            }
        )
    return out


def _records(path: Path) -> dict[int, dict[str, Any]]:
    records = {}
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:  # an interrupted writer's last line
            continue
        records[int(row["pr_number"])] = row
    return records


def _git(git_dir: Path, *args: str) -> str:
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    argv = ["git", "-C", str(git_dir), *args]
    done = subprocess.run(  # noqa: S603 - fixed git argv, no shell
        argv,  # noqa: S603, S607 - fixed argv, git from PATH
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
        check=False,
    )
    if done.returncode != 0:
        raise rf.GitError(done.stderr.strip()[:200])
    return done.stdout


@dataclass
class CorpusRepo:
    """One repo of the HOK-3612 corpus, loaded once for all of its PRs."""

    repo: str
    directory: Path
    branch: str
    records: dict[int, dict[str, Any]]
    evidence: dict[int, rf.PrEvidence]
    index: rf.HistoryIndex
    # The default branch's first-parent line, oldest first, with each commit's position
    # and the latest committer time up to it (times along the line are not monotonic).
    _line: list[str] = field(default_factory=list)
    _position: dict[str, int] = field(default_factory=dict)
    _reached: np.ndarray = field(default_factory=lambda: np.zeros(0))

    @classmethod
    def load(cls, corpus_root: Path, repo: str) -> CorpusRepo:  # noqa: ANN102
        directory = corpus_root / dataset._dir_name(repo)
        branch = json.loads((directory / "enumeration.json").read_text())["branch"]
        git_dir = directory / "repo.git"
        index = rf.build_history_index(git_dir, f"refs/heads/{branch}")
        stamps, line = [], []
        for row in _git(
            git_dir, "log", "--first-parent", "--reverse", "--format=%ct %H", f"refs/heads/{branch}"
        ).splitlines():
            stamp, sha = row.split(" ", 1)
            stamps.append(int(stamp))
            line.append(sha)
        return cls(
            repo=repo,
            directory=directory,
            branch=branch,
            records=_records(directory / "prs.jsonl"),
            evidence=load_evidence(directory),
            index=index,
            _line=line,
            _position={sha: i for i, sha in enumerate(line)},
            _reached=np.maximum.accumulate(np.array(stamps, dtype=np.int64)),
        )

    @property
    def git_dir(self) -> Path:
        return self.directory / "repo.git"

    def tip_at(self, as_of: str, base_sha: str) -> str | None:
        """Return the default branch's first-parent commit at ``as_of``: what an open PR sat on.

        Never past ``base_sha``, the commit the PR merged onto: GitHub stamps the merge a
        moment after its commit is written, so a time just before the merge can otherwise
        land on the PR's own merge commit.
        """
        cutoff = int(_parse(as_of).timestamp())
        position = int(np.searchsorted(self._reached, cutoff, side="right")) - 1
        base = self._position.get(base_sha)
        if base is not None:
            position = min(position, base)
        return self._line[position] if position >= 0 else None

    def open_row(self, number: int, as_of: str) -> tuple[dict[str, Any] | None, str | None]:
        """Return the 28 columns the live route would build at ``as_of``, or why there are none."""
        record = self.records.get(number)
        if record is None:
            return None, ERROR_NO_RECORD
        evidence = self.evidence.get(number)
        if evidence is None:
            return None, ERROR_NO_EVIDENCE
        git = rf.git_columns(
            index=self.index,
            git_dir=self.git_dir,
            base_sha=record["base_sha"],
            head_sha=record["merge_sha"],
            as_of=as_of,
            emails=rf.author_emails(record.get("author_login"), evidence),
            history_base_sha=self.tip_at(as_of, record["base_sha"]),
            email_fallback_sha=record["merge_sha"],
        )
        if not git:
            return None, ERROR_DIFF
        if git.get("feature.shape.files_touched") == 0:
            return None, ABSTAIN_EMPTY_DIFF
        identity = rf.PrIdentity(
            pr_number=number,
            author_login=record.get("author_login"),
            author_type=record.get("author_type"),
            member_commits=1,
            batched=False,
        )
        row = rf.extract_features(identity=identity, evidence=evidence, as_of=as_of, git=git)
        return {c: row.get(c) for c in rf.MODEL_COLUMNS}, None


# --------------------------------------------------------------------------- readings


def merge_readings(path: Path) -> dict[tuple[str, int, str], dict[str, Any]]:
    """Settled merge-time readings by (repo, PR, merge SHA), current reader version only."""
    readings = {}
    with path.open() as stream:
        for line in stream:
            record = json.loads(line)
            if record.get("arm_version") != la.ARM_VERSION or "answers" not in record:
                continue
            key = (record["repo"].casefold(), int(record["pr_number"]), record["merge_sha"])
            readings[key] = record
    return readings


def probabilities(
    rows: pd.DataFrame,
    artifact: Mapping[str, Any],
    answers: Sequence[Mapping[str, Any] | None],
) -> np.ndarray:
    """0.2.0's probability for each row; a row with no answer uses the feature model alone."""
    from src.arbiter.baselines import _numeric

    fitted = artifact["fitted"]
    readings = np.full((len(rows), len(v2.LLM_COLUMNS)), np.nan)
    known = np.zeros(len(rows), dtype=bool)
    for i, answer in enumerate(answers):
        if answer is not None:
            values = v2.llm_features(answer)
            readings[i] = [values[c] for c in v2.LLM_COLUMNS]
            known[i] = True
    numeric = _numeric(rows[list(fitted.columns)], artifact["categories"]).to_numpy()
    return 1 / (1 + np.exp(-fitted.log_odds(numeric, readings, known)))


def feature_probabilities(rows: pd.DataFrame, artifact: Mapping[str, Any]) -> np.ndarray:
    """Score with the feature model alone: 0.2.0's fallback when the reader gives no answer."""
    return probabilities(rows, artifact, [None] * len(rows))


def by_repo(rows: pd.DataFrame) -> Iterable[tuple[str, pd.DataFrame]]:
    """Rows grouped by repo, largest last so a slow repo does not hold up the rest."""
    sizes = rows.groupby("repo").size().sort_values()
    for repo in sizes.index:
        yield repo, rows[rows["repo"] == repo]


# --------------------------------------------------------------------------- measurement
# The criteria are frozen in docs/arbiter/hok-2824-open-state-criteria.md. Change them
# there and here together, and only before a result is seen.

CAPTURE_DROP = 0.05  # C1: at most this far below merge-time capture
CAPTURE_FLOOR = 0.15  # C1: the 95% lower bound must clear this
FLAG_RATE = (0.05, 0.20)  # C2
PRECISION_LIFT = 2.0  # C3: precision over the base rate
CALIBRATION_RATIO = (0.67, 1.5)  # C4: mean predicted over observed
MAX_ECE = 0.02  # C4: ten equal-width bins
MAX_NO_SCORE = 0.02  # C5: abstentions plus errors
MAX_ERRORS = 0.01  # C5
MIN_AGREEMENT = 0.90  # C6
MIN_POSITIVES = 10  # a repo enters macro capture with at least this many sampled positives
JULY_DROP = 0.10  # July capture this far below the cohort's marks the result provisional
ABSTENTIONS = frozenset({ABSTAIN_EMPTY_DIFF})


def _weighted(y: np.ndarray, p: np.ndarray, w: np.ndarray | None) -> tuple[np.ndarray, ...]:
    y = np.asarray(y, dtype=float)
    p = np.asarray(p, dtype=float)
    w = np.ones(len(y)) if w is None else np.asarray(w, dtype=float)
    return y, p, w


def at_threshold(
    y: np.ndarray, p: np.ndarray, threshold: float, w: np.ndarray | None = None
) -> dict[str, float | None]:
    """Weighted flag rate, capture (share of positives flagged) and precision at ``threshold``."""
    y, p, w = _weighted(y, p, w)
    flagged = p >= threshold
    flag_mass = w[flagged].sum()
    positives = (w * y).sum()
    caught = (w * y)[flagged].sum()
    return {
        "flag_rate": float(flag_mass / w.sum()),
        "capture": None if positives == 0 else float(caught / positives),
        "precision": None if flag_mass == 0 else float(caught / flag_mass),
        "base_rate": float(positives / w.sum()),
    }


def equal_width_ece(
    y: np.ndarray, p: np.ndarray, w: np.ndarray | None = None, bins: int = 10
) -> float:
    """Weighted expected calibration error over ``bins`` equal-width bins of [0, 1]."""
    y, p, w = _weighted(y, p, w)
    which = np.minimum((p * bins).astype(int), bins - 1)
    total = 0.0
    for b in np.unique(which):
        m = which == b
        mass = w[m].sum()
        total += mass * abs(np.average(p[m], weights=w[m]) - np.average(y[m], weights=w[m]))
    return float(total / w.sum())


def calibration_slope(y: np.ndarray, p: np.ndarray, w: np.ndarray | None = None) -> float:
    """Slope of a weighted logistic fit of the outcome on the predicted log-odds (1 is ideal)."""
    y, p, w = _weighted(y, p, w)
    clipped = np.clip(p, 1e-6, 1 - 1e-6)
    x = np.column_stack([np.ones(len(p)), np.log(clipped / (1 - clipped))])
    beta = np.array([0.0, 1.0])
    for _ in range(100):  # Newton's method; converges in a handful of steps
        mu = 1 / (1 + np.exp(-(x @ beta)))
        gradient = x.T @ (w * (y - mu))
        hessian = (x * (w * mu * (1 - mu))[:, None]).T @ x
        step = np.linalg.solve(hessian, gradient)
        beta = beta + step
        if np.abs(step).max() < 1e-10:
            break
    return float(beta[1])


def calibration(y: np.ndarray, p: np.ndarray, w: np.ndarray | None = None) -> dict[str, float]:
    """Mean predicted over observed, equal-width ECE, Brier and slope, all weighted."""
    y, p, w = _weighted(y, p, w)
    observed = np.average(y, weights=w)
    return {
        "mean_predicted": float(np.average(p, weights=w)),
        "observed_rate": float(observed),
        "predicted_over_observed": float(np.average(p, weights=w) / observed),
        "ece_equal_width": equal_width_ece(y, p, w),
        "brier": float(np.average((p - y) ** 2, weights=w)),
        "slope": calibration_slope(y, p, w),
    }


def no_score_rates(errors: pd.Series) -> dict[str, float]:
    """Abstentions and errors as shares of rows. ``errors`` is None where a row was built."""
    reasons = errors.dropna()
    abstained = reasons.isin(ABSTENTIONS).sum()
    failed = len(reasons) - abstained
    return {
        "rows": int(len(errors)),
        "abstained": float(abstained / len(errors)),
        "errors": float(failed / len(errors)),
        "no_score": float(len(reasons) / len(errors)),
    }


def flag_agreement(
    first: np.ndarray, second: np.ndarray, threshold: float
) -> dict[str, float | int]:
    """Share of rows flagged the same way by two probabilities, and how far they moved."""
    first = np.asarray(first, dtype=float)
    second = np.asarray(second, dtype=float)
    same = (first >= threshold) == (second >= threshold)
    change = second - first
    return {
        "rows": int(len(first)),
        "agreement": float(same.mean()) if len(first) else float("nan"),
        "median_abs_change": float(np.median(np.abs(change))) if len(first) else float("nan"),
        "mean_change": float(change.mean()) if len(first) else float("nan"),
    }


@dataclass(frozen=True)
class Measured:
    """The numbers the criteria read, all on ``final_head`` unless named ``merge``."""

    capture: float
    capture_low: float
    merge_capture: float
    flag_rate: float
    precision: float
    base_rate: float
    predicted_over_observed: float
    ece: float
    no_score: float
    errors: float
    agreement: float


def criteria(m: Measured) -> dict[str, bool]:
    """Each frozen criterion's pass or fail."""
    return {
        "C1": m.capture >= m.merge_capture - CAPTURE_DROP and m.capture_low > CAPTURE_FLOOR,
        "C2": FLAG_RATE[0] <= m.flag_rate <= FLAG_RATE[1],
        "C3": m.precision >= PRECISION_LIFT * m.base_rate,
        "C4": CALIBRATION_RATIO[0] <= m.predicted_over_observed <= CALIBRATION_RATIO[1]
        and m.ece <= MAX_ECE,
        "C5": m.no_score <= MAX_NO_SCORE and m.errors <= MAX_ERRORS,
        "C6": m.agreement >= MIN_AGREEMENT,
    }


GO, GO_WITHOUT_FLAGS, NO_GO = "go", "go_without_flags", "no_go"


def decision(passed: Mapping[str, bool]) -> str:
    """Apply the frozen decision rule."""
    if not all(passed[c] for c in ("C1", "C5", "C6")):
        return NO_GO
    return GO if all(passed.values()) else GO_WITHOUT_FLAGS


def provisional(july_capture: float | None, cohort_capture: float) -> bool:
    """Return True when July (after the reader's cutoff) falls well below the whole cohort."""
    return july_capture is not None and july_capture < cohort_capture - JULY_DROP
