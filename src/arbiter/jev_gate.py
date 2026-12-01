# ruff: noqa: ANN101 - self needs no annotation
"""Gate adapter for Rework Risk arm 4: the Jev steelman (HOK-3026).

Nothing about arm 4 is decided here. The question set, the state rules, the
hand-set weights and the gate score (``steelman_composite``) are frozen in
``jev_questions`` and ``jev_state``; this module only runs them in the shape
the gate runner expects (``docs/arbiter/hok-3026-jev-question-set.md``):

* **Score**: ``steelman_composite``, the 14 answers composed with the frozen
  weights plus the four exact merge-time facts. Used for ranking, uncalibrated.
* **Probability**: isotonic regression of the label on the score, fitted on
  training rows only (pre-registration §3). The training rows used are those
  Jev already answered in the calibration cache: a random sample of
  development rows drawn without labels (``run_jev_arm.py``). No training row
  is sent to Jev at the gate.
* **A row Jev cannot score** gets the median composite of those training rows.

Scoring sends every evaluation row not yet cached to TypeSafe. It needs
``TYPESAFE_API_KEY``, the runner's ``--content-root`` and ``HOK3026_MAX_USD``:
there is no default spend. The caches name repos: keep them outside git.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.isotonic import IsotonicRegression

from src.arbiter import jev_arm
from src.arbiter import jev_questions as jq
from src.arbiter import jev_state as js
from src.arbiter.jev_client import JevClient

ARM_ID = "hok-3026-jev-steelman"
VARIANT = "jev_steelman"

MAX_USD_VARIABLE = "HOK3026_MAX_USD"
CACHE_VARIABLE = "HOK3026_CACHE"
CALIBRATION_VARIABLE = "HOK3026_CALIBRATION_CACHE"
DEFAULT_CACHE = "~/.hokusai-private/hok-3026/gate-scores.jsonl"
DEFAULT_CALIBRATION = "~/.hokusai-private/hok-3026/dev-scores.jsonl"
# Fewer calibration rows than this means the wrong cache was given, not a small sample.
MIN_CALIBRATION_ROWS = 5000
# USD per row not yet cached: the measured mean of 300 random development PRs (HOK-3026).
EXPECTED_USD_PER_ROW = 0.00026


def read_composites(caches: Sequence[Path]) -> dict[tuple[str, int], float | None]:
    """Return each cached row's question composite, or None for a row Jev could not score."""
    found: dict[tuple[str, int], float | None] = {}
    for cache in caches:
        if not cache.exists():
            continue
        with open(cache) as f:
            for line in f:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue  # a line cut short by a crash
                if not jev_arm.is_current(record):
                    continue
                key = (record["repo"], int(record["pr_number"]))
                if "answers" in record:
                    found[key] = jq.composite(record["answers"])
                elif "error" in record:
                    found.setdefault(key, None)
    return found


def _keys(rows: pd.DataFrame) -> list[tuple[str, int]]:
    return list(zip(rows["repo"], rows["pr_number"].astype(int), strict=True))


def steelman(rows: pd.DataFrame, composite: np.ndarray) -> np.ndarray:
    """Return ``jev_questions.steelman_composite`` for rows whose composite is known."""
    code = np.array([jq.code_risk(r) for r in rows[list(jq.CODE_TERMS)].to_dict("records")])
    return (1.0 - jq.CODE_WEIGHT) * composite + jq.CODE_WEIGHT * code


@dataclass
class Fitted:
    """Arm 4 after ``fit``: the calibration and the composite for rows Jev cannot score."""

    isotonic: IsotonicRegression
    median_composite: float
    calibration_rows: int


class JevSteelmanArm:
    """Gate adapter for arm 4. Every evaluation row gets a score and a probability."""

    arm_id = ARM_ID
    version = jq.QUESTION_SET_VERSION
    expected_usd_per_row = EXPECTED_USD_PER_ROW

    def __init__(
        self,
        client_factory: Callable[[], Any] = JevClient,
        *,
        cache: Path | None = None,
        calibration: Path | None = None,
        reuse: Sequence[Path] = (),
        max_usd: float | None = None,
        min_calibration_rows: int = MIN_CALIBRATION_ROWS,
    ) -> None:
        self._client_factory = client_factory
        self._cache = cache
        self._calibration = calibration
        self._reuse = tuple(reuse)
        self._max_usd = max_usd
        self._min_calibration_rows = min_calibration_rows

    def variants(self) -> Mapping[str, str]:
        """Return the one variant, in the arm-4 role."""
        return {VARIANT: "arm4"}

    def _calibration_cache(self) -> Path:
        return (
            self._calibration
            or Path(os.environ.get(CALIBRATION_VARIABLE, DEFAULT_CALIBRATION)).expanduser()
        )

    def _gate_cache(self) -> Path:
        return self._cache or Path(os.environ.get(CACHE_VARIABLE, DEFAULT_CACHE)).expanduser()

    def fit(self, train: pd.DataFrame, context: Any) -> Fitted:
        """Fit the isotonic calibration on the training rows Jev has already answered."""
        found = read_composites([self._calibration_cache()])
        composite = np.array([found.get(key) for key in _keys(train)], dtype=float)
        known = ~np.isnan(composite)
        if known.sum() < self._min_calibration_rows:
            raise ValueError(
                f"{ARM_ID}: {int(known.sum())} training rows have a Jev answer in the "
                f"calibration cache; at least {self._min_calibration_rows} are needed"
            )
        rows = train[known]
        isotonic = IsotonicRegression(y_min=0, y_max=1, out_of_bounds="clip")
        isotonic.fit(steelman(rows, composite[known]), rows["label"].to_numpy(dtype=float))
        return Fitted(isotonic, float(np.median(composite[known])), int(known.sum()))

    def _ask(self, rows: pd.DataFrame, corpus_root: Path) -> None:
        max_usd = self._max_usd
        if max_usd is None:
            if MAX_USD_VARIABLE not in os.environ:
                raise ValueError(f"Set {MAX_USD_VARIABLE}: the most this scoring may spend")
            max_usd = float(os.environ[MAX_USD_VARIABLE])
        bases: dict[tuple[str, int], str] = {}
        for repo, group in rows.groupby("repo"):
            numbers = {int(n) for n in group["pr_number"]}
            for number, sha in js.base_shas(corpus_root, repo, numbers).items():
                bases[(repo, number)] = sha
        records = rows[["repo", "pr_number", "merge_sha", "as_of"]].to_dict("records")
        work = [(r, bases.get((r["repo"], int(r["pr_number"])))) for r in records]
        local = threading.local()

        def score(row: Mapping[str, Any], base_sha: str | None) -> dict[str, Any]:
            if base_sha is None:  # the frozen feature rows lack it: no state can be built
                return {
                    "repo": row["repo"],
                    "pr_number": int(row["pr_number"]),
                    "merge_sha": row["merge_sha"],
                    "question_set_version": jq.QUESTION_SET_VERSION,
                    "state_version": js.STATE_VERSION,
                    "error": "state_unavailable",
                }
            if not hasattr(local, "client"):
                local.client = self._client_factory()
            return jev_arm.score_row(local.client, row, base_sha, corpus_root)

        stats = jev_arm.run(work, cache=self._gate_cache(), score=score, max_usd=max_usd)
        if stats["stopped"] or stats["scored"] + stats["unscorable"] < stats["to_score"]:
            # Part of the rows is not the arm's answer. The cache keeps what is done.
            raise RuntimeError(f"{ARM_ID} stopped early ({stats['stopped']}); run it again")

    def score(self, fitted: Fitted, rows: pd.DataFrame, context: Any) -> Mapping[str, pd.DataFrame]:
        """Score every row: ``score`` is the steelman composite, ``probability`` its isotonic."""
        if context.content_root is None:
            raise ValueError(f"{ARM_ID} needs --content-root")
        caches = [self._calibration_cache(), *self._reuse, self._gate_cache()]
        keys = _keys(rows)
        found = read_composites(caches)
        missing = np.array([key not in found for key in keys], dtype=bool)
        if missing.any():
            self._ask(rows[missing], Path(context.content_root))
            found = read_composites(caches)
        composite = np.array([found.get(key) for key in keys], dtype=float)
        composite = np.where(np.isnan(composite), fitted.median_composite, composite)
        score = steelman(rows, composite)
        frame = pd.DataFrame(
            {"score": score, "probability": fitted.isotonic.predict(score)}, index=rows.index
        )
        return {VARIANT: frame}
