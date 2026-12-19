"""Score a repository window with a fitted Rework Risk artifact and resumable batches."""

from __future__ import annotations

import fcntl
import math
import re
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from threadpoolctl import threadpool_limits

from src.arbiter import llm_arm, llm_batch
from src.arbiter import rework_dataset as dataset
from src.arbiter import rework_risk_v2_arm as v2
from src.arbiter.baselines import _numeric
from src.arbiter.rework_consent import require_consent
from src.arbiter.rework_model import file_sha256, load_model, repo_digest, write_artifact

REPO_PATTERN = re.compile(r"[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9_.-]+")
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")


def _timestamp(value: str) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _window_rows(
    corpus: Path, repo: str, start: pd.Timestamp, end: pd.Timestamp, columns: tuple[str, ...]
) -> pd.DataFrame:
    path = corpus / dataset._dir_name(repo) / "features.jsonl.gz"
    records = []
    seen = set()
    for row in dataset._read_jsonl(path):
        dataset._check_feature_row(repo, path, row)
        stamp = _timestamp(row["as_of"])
        if not start <= stamp < end:
            continue
        number = row["pr_number"]
        sha = row["merge_sha"]
        base = row.get("base_sha")
        if (
            not isinstance(number, int)
            or isinstance(number, bool)
            or number < 1
            or number in seen
            or not SHA_PATTERN.fullmatch(sha)
            or (base is not None and not SHA_PATTERN.fullmatch(base))
        ):
            raise ValueError("Invalid or duplicate PR identity in the scoring window")
        seen.add(number)
        records.append(
            {
                "repo": repo,
                "pr_number": number,
                "merge_sha": sha,
                "as_of": stamp,
                "base_sha": base,
                **{c: row["features"][c] for c in columns},
            }
        )
    return (
        pd.DataFrame.from_records(
            records, columns=["repo", "pr_number", "merge_sha", "as_of", "base_sha", *columns]
        )
        .sort_values(["as_of", "pr_number"])
        .reset_index(drop=True)
    )


def _predictions(
    rows: pd.DataFrame, cached: dict, fitted: v2.Fitted, categories: dict, threshold: float
) -> list[dict[str, Any]]:
    if rows.empty:
        return []
    readings = np.full((len(rows), len(v2.LLM_COLUMNS)), np.nan)
    known = np.zeros(len(rows), dtype=bool)
    for i, row in enumerate(rows.to_dict("records")):
        record = cached.get(llm_batch.cache_key(row), {})
        if "answers" in record:
            features = v2.llm_features(record["answers"])
            readings[i] = [features[c] for c in v2.LLM_COLUMNS]
            known[i] = True
    numeric = _numeric(rows[list(fitted.columns)], categories).to_numpy()
    with threadpool_limits(limits=1):
        probabilities = 1 / (1 + np.exp(-fitted.log_odds(numeric, readings, known)))
    ranked = sorted(range(len(rows)), key=lambda i: (-probabilities[i], rows.at[i, "pr_number"]))
    return [
        {
            "pr_number": int(rows.at[i, "pr_number"]),
            "merge_sha": rows.at[i, "merge_sha"],
            # What the model could see: the report checks this is not after the merge.
            "as_of": rows.at[i, "as_of"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "probability": float(probabilities[i]),
            "flagged": bool(probabilities[i] >= threshold),
            "within_repo_rank": rank,
            "model_answer_obtained": bool(known[i]),
        }
        for rank, i in enumerate(ranked, start=1)
    ]


def _request_batches(
    rows: pd.DataFrame, corpus: Path, cache: Path, cap_usd: float
) -> dict[str, Any]:
    import anthropic

    try:
        return llm_batch.run(
            rows,
            corpus_root=corpus,
            cache=cache,
            max_usd=cap_usd,
            match_merge_sha=True,
            client_factory=lambda: llm_arm.LlmClient(max_retries=0),
        )
    except (anthropic.APIError, TypeError) as error:
        # The provider's own words say whether this is a bad key, an empty balance or a
        # rate limit. They never hold PR text. The traceback is dropped: it can.
        status = getattr(error, "status_code", None)
        body = getattr(error, "body", None)
        provider = body.get("error", {}) if isinstance(body, dict) else {}
        said = provider.get("message") if isinstance(provider, dict) else None
        detail = (
            type(error).__name__ + (f" {status}" if status else "") + (f": {said}" if said else "")
        )
        raise ValueError(
            f"Batch provider request failed ({detail}). Readings already paid for are kept: "
            "fix the cause and retry with the same cache."
        ) from None


def score_repository(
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
) -> bool:
    """Write scores and spend, returning whether every available reading was settled."""
    if not REPO_PATTERN.fullmatch(repo) or "__" in repo.split("/")[0]:
        raise ValueError("Expected a GitHub owner/repository")
    if visibility == "private":
        # 0.2.0 sends PR text to a provider the private-repo disclosure does not name (HOK-3722).
        raise ValueError(
            "Private repositories are scored only with the fine-tuned model (a .json manifest)"
        )
    require_consent(repo, visibility, consent)
    if not math.isfinite(cap_usd) or cap_usd < 0:
        raise ValueError("Cap must be finite and non-negative")
    lower, upper = _timestamp(start), _timestamp(end)
    if not lower < upper:
        raise ValueError("Expected the window start to precede its end")
    artifact = load_model(model)
    model_sha256 = file_sha256(model)
    digest = repo_digest(repo)
    if digest in artifact["training_repositories"]:
        raise ValueError("This repository was used in training and cannot be scored as unseen")
    fitted = artifact["fitted"]
    rows = _window_rows(corpus, repo, lower, upper, fitted.columns)
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cache = cache_dir / f"{digest}.jsonl"
    lock = cache.with_suffix(".lock")
    if out.resolve() in {
        model.resolve(),
        cache.resolve(),
        lock.resolve(),
        llm_batch._pending_file(cache).resolve(),
    }:
        raise ValueError("Scores output must have its own path")
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        cached = llm_batch.cached_rows(cache)
        missing = rows.loc[
            rows["base_sha"].notna()
            & pd.Series(
                [llm_batch.cache_key(row) not in cached for row in rows.to_dict("records")],
                index=rows.index,
                dtype=bool,
            )
        ]
        stats = {"usd": 0.0, "stopped": None, "failed": 0}
        if llm_batch._read_pending(cache) or (
            not missing.empty and cap_usd >= llm_batch.RESERVED_USD_PER_ROW
        ):
            stats = _request_batches(missing, corpus, cache, cap_usd)
            cached = llm_batch.cached_rows(cache)
        unresolved = sum(
            llm_batch.cache_key(row) not in cached for row in missing.to_dict("records")
        )
        window_cost = sum(
            llm_batch.cost_usd(cached.get(llm_batch.cache_key(row), {}))
            for row in rows.to_dict("records")
        )
        provenance = artifact["provenance"]
        output = {
            "header": {
                "schema_version": "rework_risk_scores/1.1.0",
                "repo": repo,
                "split": "leave-repo-out",
                "window": {"from": lower.isoformat(), "until": upper.isoformat()},
                "model": provenance,
                "model_file_sha256": model_sha256,
                "training_repository_count": len(artifact["training_repositories"]),
                "complete": unresolved == 0,
                "unresolved_readings": unresolved,
                "spend": {
                    "cap_usd": cap_usd,
                    "actual_usd": stats["usd"],
                    "window_usd": window_cost,
                    "pricing": "batch",
                    "reservation_usd_per_row": llm_batch.RESERVED_USD_PER_ROW,
                },
            },
            "rows": _predictions(
                rows, cached, fitted, artifact["categories"], provenance["threshold"]["probability"]
            ),
        }
        write_artifact(out, output)
    return unresolved == 0
