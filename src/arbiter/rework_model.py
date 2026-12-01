# ruff: noqa: ANN101

"""Fit and persist the frozen Rework Risk model from an assembled development dataset."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import joblib
import numpy as np
import pandas as pd
import sklearn
from threadpoolctl import threadpool_limits

from src.arbiter import llm_arm
from src.arbiter import rework_dataset as dataset
from src.arbiter import rework_risk_v2_arm as v2
from src.arbiter.feature_audit import print_manifest
from src.arbiter.gate import GATE_TARGET_DEFINITION, HOLDOUT_SHA256, PRIMARY_HORIZON, ArmContext
from src.arbiter.rework_threshold import estimate_threshold

MODEL_SCHEMA = "rework_risk_model/1.1.0"
# 1.0.0 artifacts still score. They lack the training cutoffs a report needs,
# so their scores carry nulls there and a report built from them is refused.
READABLE_MODEL_SCHEMAS = ("rework_risk_model/1.0.0", MODEL_SCHEMA)


def repo_digest(repo: str) -> str:
    """Record training membership without writing repository names into report provenance."""
    return hashlib.sha256(repo.casefold().encode()).hexdigest()


class CachedReader(v2.Reader):
    """Decode development caches once and serve them without issuing requests."""

    def __init__(self, caches: list[Path]) -> None:
        self.answers = v2.read_answers(caches)
        super().__init__(cache=caches[-1], max_usd=0, offline=True)

    def read(self, rows: pd.DataFrame, corpus_root: Path) -> tuple[np.ndarray, np.ndarray]:
        """Look up frozen reader inputs for the supplied development rows."""
        values = np.full((len(rows), len(v2.LLM_COLUMNS)), np.nan)
        known = np.zeros(len(rows), dtype=bool)
        for i, key in enumerate(zip(rows["repo"], rows["pr_number"], strict=True)):
            answer = self.answers.get(key)
            if answer is not None:
                values[i] = answer
                known[i] = True
        return values, known


def fit_model(root: Path, caches: list[Path]) -> dict[str, Any]:
    """Fit all development rows and estimate the threshold before saving the artifact."""
    source = dataset.load_dataset(root)
    target = source.provenance["target"]
    commitment = source.provenance["evaluation_slice"]["sha256"]
    if commitment != HOLDOUT_SHA256 or (target["definition_version"], target["horizon_days"]) != (
        GATE_TARGET_DEFINITION,
        PRIMARY_HORIZON,
    ):
        raise ValueError("Expected the assembled HOK-3028 development dataset and target")
    columns = tuple(c for c in source.feature_columns if c.startswith("feature."))
    manifest = print_manifest()
    categories = {
        e["name"]: e["categories"]
        for e in manifest["entries"]
        if e["name"] in columns and e["kind"] == "category" and "categories" in e
    }
    rows = source.rows.sort_values(["as_of", "repo", "pr_number"]).reset_index(drop=True)
    reader = CachedReader(caches)
    context = ArmContext(columns, categories, content_root=root)
    with threadpool_limits(limits=1):
        threshold = estimate_threshold(rows, context, reader)
        fitted = v2.ReworkRiskV2Arm(reader).fit(rows, context)
    return {
        "schema_version": MODEL_SCHEMA,
        "provenance": {
            "model_version": v2.ARM_VERSION,
            "recipe_sha256": v2.frozen_sha256(),
            "training_rows": len(rows),
            "training_rows_sha256": source.provenance["files"][dataset.ROWS_FILE],
            "training_rows_merged_before": rows["as_of"].max().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "training_dataset_created_at": source.provenance["created_at"],
            "target": target,
            "feature_manifest_version": manifest["manifest_version"],
            "reader": {"model": llm_arm.MODEL, "knowledge_cutoff": llm_arm.KNOWLEDGE_CUTOFF},
            "threshold": threshold,
            "scikit_learn_version": sklearn.__version__,
        },
        "training_repositories": tuple(sorted(repo_digest(r) for r in rows["repo"].unique())),
        "categories": categories,
        "fitted": fitted,
    }


def file_sha256(path: Path) -> str:
    """Identify the exact model file a scores file came from."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_artifact(path: Path, value: Any, *, model: bool = False) -> None:
    """Atomically replace a local result, with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            if model:
                joblib.dump(value, temp, compress=3, protocol=5)
            else:
                temp.write((json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode())
            temp.flush()
            os.fsync(temp.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def load_model(path: Path) -> dict[str, Any]:
    """Load a locally fitted, trusted model and check its recipe and runtime."""
    artifact = joblib.load(path)
    provenance = artifact["provenance"]
    if (
        artifact["schema_version"] not in READABLE_MODEL_SCHEMAS
        or provenance["recipe_sha256"] != v2.frozen_sha256()
        or provenance["feature_manifest_version"] != dataset.FEATURE_MANIFEST_VERSION
        or provenance["scikit_learn_version"] != sklearn.__version__
    ):
        raise ValueError("Incompatible fitted Rework Risk artifact")
    return artifact
