#!/usr/bin/env python3
# ruff: noqa: T201 - a command-line script; it prints digests and pooled numbers only
"""Replay open-PR scoring on the HOK-3612 held-out repos (HOK-2824).

    prepare   rebuild each held-out PR's row at its open score points (no model, no outcomes)
    reread    re-read a fixed subset at its final-head state, under a spend cap
    evaluate  score and measure, against the criteria frozen in docs/arbiter (see that file)

Everything identifying stays under ~/.hokusai-private/hok-2824. Output names repos by
digest only, and never holds PR text.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.arbiter import outcome_model as om  # noqa: E402
from src.arbiter import rework_open_replay as ro  # noqa: E402

PRIVATE = Path("~/.hokusai-private/hok-2824").expanduser()
SNAPSHOT = Path("~/hokusai-data/hok-3612-rollout-eligibility/snapshots/hok-3612-315f4f0c922f")
CORPUS = Path("~/hokusai-data/hok-3612-rollout-eligibility/corpus")
SNAPSHOT_ID = "hok-3612-315f4f0c922f"
VIEW = "holdout-evaluation-private"
READINGS = Path("~/.hokusai-private/hok-3625/frontier.jsonl")
REREAD_ROWS = 300
REREAD_CAP_USD = 15.0
MODEL = Path("~/.hokusai-private/rework-risk/rework-risk-0.2.0-m1.1.0.joblib")
CRITERIA = Path(__file__).resolve().parents[2] / "docs/arbiter/hok-2824-open-state-criteria.md"
JULY = ("2026-07-01", "2026-08-01")  # merged after the reader's knowledge cutoff
MIN_JULY_REPOS = 5  # below this, July and the cohort are compared pooled, not per repo
MERGE = "merge"


def _digest(repo: str) -> str:
    return hashlib.sha256(repo.encode()).hexdigest()[:12]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def holdout_rows() -> pd.DataFrame:
    """Return the held-out view HOK-3612 handed over, checked by digest, without bots."""
    folder = SNAPSHOT.expanduser()
    handoff = json.loads((folder / "handoff.json").read_text())
    if handoff["snapshot_id"] != SNAPSHOT_ID:
        raise ValueError("Unexpected snapshot")
    entry = handoff["views"][VIEW]
    path = folder / entry["file"]
    if _sha256(path) != entry["sha256"]:
        raise ValueError("The held-out view is not the file the snapshot handed over")
    return om._without_bots(pd.read_parquet(path))


def _head_times(repo: str, numbers: list[int]) -> dict[int, dict[str, Any]]:
    cache = PRIVATE / "head-times" / f"{_digest(repo)}.json"
    have: dict[int, dict[str, Any]] = {}
    if cache.exists():
        have = {int(k): v for k, v in json.loads(cache.read_text()).items()}
    missing = [n for n in numbers if n not in have]
    if missing:
        have.update(ro.head_commit_times(repo, missing))
        cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        cache.write_text(json.dumps({str(k): v for k, v in have.items()}))
    return have


def _prepare_repo(repo: str, numbers: list[int]) -> list[dict[str, Any]]:
    heads = _head_times(repo, numbers)
    corpus = ro.CorpusRepo.load(CORPUS.expanduser(), repo)
    out = []
    for number in numbers:
        evidence = corpus.evidence.get(number)
        record = corpus.records.get(number)
        base = {"repo": repo, "pr_number": number}
        if evidence is None or record is None or not evidence.merged_at:
            error = ro.ERROR_NO_EVIDENCE if record is not None else ro.ERROR_NO_RECORD
            out.extend({**base, "point": p, "error": error} for p in ro.POINTS)
            continue
        times = ro.score_times(
            evidence.created_at, evidence.merged_at, heads.get(number, {}).get("committed_at")
        )
        for point in ro.POINTS:
            as_of = times.get(point)
            if as_of is None:
                out.append({**base, "point": point, "error": ro.ERROR_HEAD_TIME})
                continue
            row, why = corpus.open_row(number, as_of)
            out.append(
                {
                    **base,
                    "point": point,
                    "as_of": as_of,
                    "head_oid_matches": heads.get(number, {}).get("oid") == record.get("head_sha"),
                    "error": why,
                    **(row or {}),
                }
            )
    return out


def prepare(args: argparse.Namespace) -> int:
    """Rebuild every held-out row at both score points. Reads no outcome and no model."""
    rows = holdout_rows()
    PRIVATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    work = {
        repo: sorted(group["pr_number"].astype(int).tolist()) for repo, group in ro.by_repo(rows)
    }
    if args.limit:
        work = {repo: numbers[: args.limit] for repo, numbers in work.items()}
    results: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(_prepare_repo, repo, numbers): repo for repo, numbers in work.items()
        }
        for future in as_completed(futures):
            repo = futures[future]
            try:
                part = future.result()
            except Exception as error:  # noqa: BLE001 - report by digest and go on
                print(json.dumps({"repo_sha256": _digest(repo), "error": type(error).__name__}))  # noqa: T201
                continue
            results.extend(part)
            errors = pd.Series([r["error"] for r in part]).value_counts(dropna=False).to_dict()
            print(
                json.dumps(
                    {
                        "repo_sha256": _digest(repo),
                        "rows": len(part),
                        "errors": {str(k): v for k, v in errors.items()},
                    }
                )
            )  # noqa: T201,E501
    out = PRIVATE / ("open-rows.sample.parquet" if args.limit else "open-rows.parquet")
    pd.DataFrame(results).to_parquet(out)
    out.chmod(0o600)
    print(json.dumps({"written": len(results), "file_sha256": _sha256(out)[:16]}))  # noqa: T201
    return 0


def reread(args: argparse.Namespace) -> int:
    """Re-read a fixed subset at its final-head state, under the spend cap."""
    from src.arbiter import llm_batch
    from src.arbiter import rework_risk_v2_arm as v2

    rows = ro.holdout_sample(holdout_rows())
    opened = pd.read_parquet(PRIVATE / "open-rows.parquet")
    heads = opened[(opened["point"] == "final_head") & opened["error"].isna()]
    rows = rows.merge(
        heads[["repo", "pr_number", "as_of"]], on=["repo", "pr_number"], suffixes=("_merge", "")
    )
    # A fixed subset chosen by identity alone, before any reading or outcome is seen.
    order = v2.sample_order(rows["repo"], rows["pr_number"])
    rows = rows.assign(order=order).sort_values("order").head(REREAD_ROWS)
    rows["as_of"] = pd.to_datetime(rows["as_of"], utc=True)
    rows["base_sha"] = None
    stats = llm_batch.run(
        rows.drop(columns=["order"]),
        corpus_root=CORPUS.expanduser(),
        cache=PRIVATE / "final-head-readings.jsonl",
        max_usd=min(args.cap_usd, REREAD_CAP_USD),
        match_merge_sha=True,
    )
    print(
        json.dumps(
            {k: stats[k] for k in ("to_score", "scored", "unscorable", "failed", "usd", "stopped")}
        )
    )  # noqa: T201,E501
    return 0


def _answers(rows: pd.DataFrame, readings: dict[tuple[str, int, str], dict[str, Any]]) -> list[Any]:
    return [
        (readings.get((r.casefold(), int(n), m)) or {}).get("answers")
        for r, n, m in zip(rows["repo"], rows["pr_number"], rows["merge_sha"], strict=True)
    ]


def _point_frame(sample: pd.DataFrame, opened: pd.DataFrame, point: str) -> pd.DataFrame:
    """Return the sample rebuilt at ``point``, in order, with its labels and weights."""
    if point == MERGE:
        return sample
    at = opened[opened["point"] == point].drop(columns=["point"])
    keep = ["repo", "pr_number", "merge_sha", "label", "weight", "as_of_merge"]
    merged = sample.rename(columns={"as_of": "as_of_merge"})[keep].merge(
        at, on=["repo", "pr_number"], how="left", validate="one_to_one"
    )
    return merged


def _macro(
    frame: pd.DataFrame, names: list[str], resamples: int, min_positives: int = ro.MIN_POSITIVES
) -> tuple[Any, int]:
    """Two-stage bootstrap of macro capture over repos with enough sampled positives."""
    from src.arbiter import outcome_eval as oe

    counts = frame.groupby("repo")["label"].sum()
    eligible = counts[counts >= min_positives].index
    repos = oe.repo_scores(frame[frame["repo"].isin(eligible)], names)
    return oe.captures(repos, names, resamples=resamples), len(repos)


def _less(name: str, reference: str) -> dict[str, float]:
    """Weights for one capture less another; a score less itself is zero."""
    return {name: 0.0} if name == reference else {name: 1.0, reference: -1.0}


def _merge_of(name: str) -> str:
    return f"features.{MERGE}" if name.startswith("features.") else MERGE


def _pooled(frame: pd.DataFrame, name: str) -> float | None:
    from src.arbiter import outcome_eval as oe

    return oe.RepoScores(frame["label"], frame["weight"], {name: frame[name]}).capture(name)


def _reread_check(
    scored: pd.DataFrame,
    readings: dict[tuple[str, int, str], dict[str, Any]],
    artifact: Any,
    threshold: float,
) -> dict[str, Any] | None:
    path = PRIVATE / "final-head-readings.jsonl"
    if not path.exists():
        return None
    again = ro.merge_readings(path)
    rows = scored[
        [
            (r.casefold(), int(n), m) in again
            for r, n, m in zip(
                scored["repo"], scored["pr_number"], scored["merge_sha"], strict=True
            )
        ]
    ]
    keys = [
        (r.casefold(), int(n), m)
        for r, n, m in zip(rows["repo"], rows["pr_number"], rows["merge_sha"], strict=True)
    ]
    before = ro.probabilities(
        rows, artifact, [(readings.get(k) or {}).get("answers") for k in keys]
    )
    after = ro.probabilities(rows, artifact, [again[k]["answers"] for k in keys])
    same_prompt = np.array(
        [
            ((readings.get(k) or {}).get("state") or {}).get("state_sha256")
            == (again[k].get("state") or {}).get("state_sha256")
            for k in keys
        ]
    )
    attempted = sum(1 for _ in path.open())
    return {
        "attempted": attempted,
        **ro.flag_agreement(before, after, threshold),
        "identical_prompt": {
            "rows": int(same_prompt.sum()),
            **{
                k: v
                for k, v in ro.flag_agreement(
                    before[same_prompt], after[same_prompt], threshold
                ).items()
                if k != "rows"
            },
        },
        "changed_prompt": {
            "rows": int((~same_prompt).sum()),
            **{
                k: v
                for k, v in ro.flag_agreement(
                    before[~same_prompt], after[~same_prompt], threshold
                ).items()
                if k != "rows"
            },
        },
    }


def evaluate(args: argparse.Namespace) -> int:
    """Measure open-state scoring against the frozen criteria. Prints pooled numbers only."""
    import numpy as np  # noqa: F401 - used by helpers through module scope

    from src.arbiter import rework_model

    criteria_sha = _sha256(CRITERIA)
    if args.criteria_sha256 and criteria_sha != args.criteria_sha256:
        raise SystemExit("The criteria file changed since it was frozen")
    model_path = MODEL.expanduser()
    artifact = rework_model.load_model(model_path)
    threshold = float(artifact["provenance"]["threshold"]["probability"])
    population = holdout_rows()
    sample = ro.holdout_sample(population)
    opened = pd.read_parquet(PRIVATE / "open-rows.parquet")
    readings = ro.merge_readings(READINGS.expanduser())

    # C5 on every held-out PR, at the primary point.
    no_score = {
        point: ro.no_score_rates(opened.loc[opened["point"] == point, "error"])
        for point in ro.POINTS
    }

    frames = {point: _point_frame(sample, opened, point) for point in (MERGE, *ro.POINTS)}
    unscored = np.zeros(len(sample), dtype=bool)
    for point in ro.POINTS:
        unscored |= frames[point]["error"].notna().to_numpy()
    answers = _answers(sample, readings)
    if any(a is None for a in answers):
        raise SystemExit("A sampled row has no merge-time reading")
    scored = sample.loc[
        ~unscored, ["repo", "pr_number", "merge_sha", "label", "weight", "as_of"]
    ].reset_index(drop=True)
    kept = [a for a, u in zip(answers, unscored, strict=True) if not u]
    for point, frame in frames.items():
        frame = frame.loc[~unscored].reset_index(drop=True)
        scored[point] = ro.probabilities(frame, artifact, kept)
        scored[f"features.{point}"] = ro.feature_probabilities(frame, artifact)
    names = [MERGE, *ro.POINTS, *(f"features.{p}" for p in (MERGE, *ro.POINTS))]
    macro, repos_in_macro = _macro(scored, names, args.resamples)

    y, w = scored["label"].to_numpy(), scored["weight"].to_numpy()
    per_point = {}
    for name in names:
        p = scored[name].to_numpy()
        per_point[name] = {
            "top_decile_capture": macro.point({name: 1.0}),
            "ci95": macro.interval({name: 1.0}),
            "minus_merge": macro.point(_less(name, _merge_of(name))),
            "minus_merge_ci95": macro.interval(_less(name, _merge_of(name))),
            "pooled_capture": _pooled(scored, name),
            **ro.at_threshold(y, p, threshold, w),
            **ro.calibration(y, p, w),
        }

    # The feature model on every held-out PR (no reading needed), as a larger sample.
    everyone = population.assign(weight=population["sample_weight"].astype(float))
    everyone = everyone.reset_index(drop=True)
    at = {p: _point_frame(everyone, opened, p) for p in ro.POINTS}
    usable = np.logical_and.reduce([at[p]["error"].isna().to_numpy() for p in ro.POINTS])
    full = everyone.loc[usable, ["repo", "pr_number", "label", "weight"]].reset_index(drop=True)
    full[MERGE] = ro.feature_probabilities(everyone.loc[usable].reset_index(drop=True), artifact)
    for point, frame in at.items():
        full[point] = ro.feature_probabilities(frame.loc[usable].reset_index(drop=True), artifact)
    full_names = [MERGE, *ro.POINTS]
    full_macro, full_repos = _macro(full, full_names, args.resamples)
    features_all = {
        n: {
            "top_decile_capture": full_macro.point({n: 1.0}),
            "ci95": full_macro.interval({n: 1.0}),
            "minus_merge": full_macro.point(_less(n, MERGE)),
            "minus_merge_ci95": full_macro.interval(_less(n, MERGE)),
            **ro.at_threshold(full["label"], full[n], threshold, full["weight"]),
            **ro.calibration(full["label"], full[n], full["weight"]),
        }
        for n in full_names
    }

    # July 2026: merged after the reader's knowledge cutoff.
    merged_at = pd.to_datetime(scored["as_of"], utc=True)
    july = scored[
        (merged_at >= pd.Timestamp(JULY[0], tz="UTC"))
        & (merged_at < pd.Timestamp(JULY[1], tz="UTC"))
    ]
    july_counts = july.groupby("repo")["label"].sum()
    july_repos = int((july_counts >= ro.MIN_POSITIVES).sum())
    if july_repos >= MIN_JULY_REPOS:
        july_macro, _ = _macro(july, ["final_head"], args.resamples)
        # Context only: the whole cohort on the same repos July's macro covers.
        same = july_counts[july_counts >= ro.MIN_POSITIVES].index
        same_repos = scored[scored["repo"].isin(same)]
        same_repos_capture = _macro(same_repos, ["final_head"], 0)[0].point({"final_head": 1.0})
        july_capture, cohort_capture, rule = (
            july_macro.point({"final_head": 1.0}),
            per_point["final_head"]["top_decile_capture"],
            "macro",
        )
    else:
        july_capture, cohort_capture, rule = (
            _pooled(july, "final_head"),
            _pooled(scored, "final_head"),
            "pooled",
        )
        same_repos_capture = None
    july_report = {
        "rows": int(len(july)),
        "positives": int(july["label"].sum()),
        "repos_with_10_positives": july_repos,
        "compared": rule,
        "final_head_top_decile_capture": july_capture,
        "cohort_top_decile_capture": cohort_capture,
        "cohort_capture_on_july_repos": same_repos_capture,
        "pooled_capture": {n: _pooled(july, n) for n in (MERGE, *ro.POINTS)},
        **{
            f"final_head_at_threshold_{k}": v
            for k, v in ro.at_threshold(
                july["label"], july["final_head"], threshold, july["weight"]
            ).items()
        },
        "provisional": ro.provisional(july_capture, cohort_capture),
    }

    head_rows = frames["final_head"].loc[~unscored].reset_index(drop=True)
    reread = _reread_check(head_rows, readings, artifact, threshold)
    head = per_point["final_head"]
    measured = ro.Measured(
        capture=head["top_decile_capture"],
        capture_low=head["ci95"][0],
        merge_capture=per_point[MERGE]["top_decile_capture"],
        flag_rate=head["flag_rate"],
        precision=head["precision"] or 0.0,
        base_rate=head["base_rate"],
        predicted_over_observed=head["predicted_over_observed"],
        ece=head["ece_equal_width"],
        no_score=no_score["final_head"]["no_score"],
        errors=no_score["final_head"]["errors"],
        agreement=float("nan") if reread is None else reread["agreement"],
    )
    passed = ro.criteria(measured)
    verdict = ro.decision(passed) if reread is not None else "pending_reread"
    report = {
        "issue": "HOK-2824",
        "criteria_sha256": criteria_sha,
        "model": artifact["provenance"]["model_version"],
        "model_sha256": _sha256(model_path),
        "snapshot": SNAPSHOT_ID,
        "open_rows_sha256": _sha256(PRIVATE / "open-rows.parquet"),
        "threshold": threshold,
        "resamples": args.resamples,
        "sample": {
            "rows": int(len(sample)),
            "positives": int(sample["label"].sum()),
            "unscored_dropped": int(unscored.sum()),
            "repos_in_macro": repos_in_macro,
        },
        "no_score": no_score,
        "points": per_point,
        "features_all_rows": {
            "rows": int(len(full)),
            "repos_in_macro": full_repos,
            "points": features_all,
        },
        "july": july_report,
        "reread": reread,
        "criteria": passed
        if reread is not None
        else {k: v for k, v in passed.items() if k != "C6"},
        "decision": verdict,
    }
    out = PRIVATE / "evaluation.json"
    out.write_text(json.dumps(report, indent=2, default=float))
    out.chmod(0o600)
    print(json.dumps(report, indent=2, default=float))  # noqa: T201 - pooled numbers, no repo
    return 0


def main() -> int:
    """Run one phase."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="phase", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--limit", type=int, default=0, help="PRs per repo, for a smoke run")
    r = sub.add_parser("reread")
    r.add_argument("--cap-usd", type=float, default=REREAD_CAP_USD)
    e = sub.add_parser("evaluate")
    e.add_argument("--resamples", type=int, default=10_000)
    e.add_argument("--criteria-sha256", default="", help="refuse to run if the frozen file changed")
    args = parser.parse_args()
    return {"prepare": prepare, "reread": reread, "evaluate": evaluate}[args.phase](args)


if __name__ == "__main__":
    raise SystemExit(main())
