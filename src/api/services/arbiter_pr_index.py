"""Build and query the hosted PR browser's compact, suppression-aware index."""

import re
from datetime import datetime
from typing import Any

PR_PAGE_SIZE = 20
VIEWS = ("reworked", "flagged", "caught", "missed", "all")
FILTERS = {
    "author": ("agent", "not_agent_signal", "unknown"),
    "outcome": ("reworked", "held-up", "unknown"),
    "score": ("flagged", "below-threshold", "unknown"),
    "files": ("1", "2_5", "6_15", "16_plus", "unknown"),
    "lines": ("0-50", "51-200", "201-500", "501-plus", "unknown"),
    "tests": ("true", "false", "unknown"),
}
Index = dict[str, Any]


def _valid_date(value: str) -> bool:
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _is_shown(result: dict, floor: int) -> bool:
    return (
        result["status"] != "suppressed"
        and result["counts"]["positive"] >= floor
        and "reworked_below_floor" not in result["suppression_reasons"]
    )


def _portable_calibrations(retrospective: dict) -> list[tuple[str, dict]]:
    results = {}
    for result in retrospective["results"]:
        if result["segment"] == "all" and result["period"] == "all":
            results.setdefault(result["calibration_ref"], result)

    portable = {}
    for calibration in retrospective["calibrations"]:
        ref = calibration["calibration_ref"]
        if (
            calibration["kind"] == "portable"
            and calibration["status"] == "available"
            and calibration["threshold"]
            and (not calibration["fit"] or _valid_date(calibration["fit"]["labels_observed_by"]))
            and ref in results
        ):
            portable.setdefault(calibration["head_ref"], (ref, results[ref]))

    return [
        portable[head["head_ref"]]
        for head in retrospective["heads"]
        if head["head_ref"] in portable
        and head["head_id"] == "rework-risk"
        and head["target"] == "cr-0.2.0"
        and head["horizon_days"] == 30
        and head["reader"]
        and _valid_date(head["reader"]["knowledge_cutoff"])
        and _valid_date(head["training"]["labels_observed_by"])
    ]


def _display_fields(report: dict) -> tuple[str | None, bool, bool, bool]:
    # Match the site's portable calibration selection and display suppression.
    if report["schema_version"] != "arbiter_report/v2" or report["data_origin"] != "scan":
        return None, False, False, False
    retrospective = report["retrospective"]
    if retrospective["status"] == "unavailable":
        return None, False, False, False
    calibrations = _portable_calibrations(retrospective)
    if not calibrations:
        return None, False, False, False
    floor = report["policy"]["min_reworked_for_retrospective"]
    ref, result = next(
        (
            pair
            for pair in calibrations
            if _is_shown(pair[1], floor) and not pair[1]["recall"]["suppressed"]
        ),
        calibrations[0],
    )
    shown = _is_shown(result, floor)
    outcomes = shown and not result["base_rate"]["suppressed"]
    flags = shown and not result["flag_rate"]["suppressed"]
    return ref, outcomes, flags, outcomes and flags and not result["recall"]["suppressed"]


def _lines_bucket(value: int | None) -> str:
    if value is None:
        return "unknown"
    return next(
        (
            label
            for limit, label in ((50, "0-50"), (200, "51-200"), (500, "201-500"))
            if value <= limit
        ),
        "501-plus",
    )


def _pr_row(pr: dict, ref: str | None, show_outcomes: bool, show_flags: bool) -> dict:
    target = next(
        (
            row
            for row in pr.get("targets", [])
            if row["target"] == "cr-0.2.0" and row["horizon_days"] == 30
        ),
        None,
    )
    prediction = next(
        (row for row in pr.get("predictions", []) if row["calibration_ref"] == ref),
        None,
    )
    features = pr.get("features") or {}
    merged_at = pr.get("merged_at") or ""
    score = prediction["score"] if prediction and show_flags else None
    flagged = prediction["flagged"] if prediction and show_flags else None
    positive = (
        target["positive"] if show_outcomes and target and target["status"] == "mature" else None
    )
    tests = features.get("tests_changed")
    return {
        "number": pr["pr_number"],
        "mergedAt": merged_at,
        "month": merged_at[:7],
        "author": pr.get(
            "agent_at_merge",
            ((pr.get("attribution") or {}).get("agent") or {}).get("status") or "unknown",
        ),
        "outcome": "unknown" if positive is None else ("reworked" if positive else "held-up"),
        "score": score,
        "flagged": flagged,
        "scoreBand": "unknown" if score is None else ("flagged" if flagged else "below-threshold"),
        "files": features.get("files_touched_bucket") or "unknown",
        "lines": _lines_bucket(features.get("loc_touched")),
        "tests": "unknown" if tests is None else str(tests).lower(),
    }


def build_pr_index(report: dict) -> Index:
    """Project only fields visible to the PR browser and sort once."""
    ref, outcomes, flags, catch = _display_fields(report)
    rows = [_pr_row(pr, ref, outcomes, flags) for pr in report["prs"]]
    rows.sort(key=lambda row: (row["mergedAt"], row["number"]), reverse=True)
    return {
        "rows": rows,
        "months": sorted({row["month"] for row in rows if row["month"]}, reverse=True),
        "views": {
            "reworked": outcomes,
            "flagged": flags,
            "caught": catch,
            "missed": catch,
            "all": True,
        },
    }


def _row_views(row: dict) -> tuple[str, ...]:
    if row["outcome"] == "reworked":
        return (
            ("all", "reworked", "flagged", "caught")
            if row["flagged"]
            else ("all", "reworked", "missed")
        )
    return ("all", "flagged") if row["flagged"] else ("all",)


def query_pr_index(index: Index, query: dict[str, str]) -> dict:
    """Return the existing PR browser's counts and one bounded page."""
    options = {**FILTERS, "month": index["months"]}
    filters = {
        ("scoreBand" if key == "score" else key): query[key]
        for key, values in options.items()
        if query.get(key) in values
    }
    view = query["view"] if query.get("view") in VIEWS else "all"
    counts = {key: 0 if index["views"][key] else None for key in VIEWS}
    selected = []
    for row in index["rows"]:
        if any(row[key] != value for key, value in filters.items()):
            continue
        views = _row_views(row)
        for key in views:
            if counts[key] is not None:
                counts[key] += 1
        if counts[view] is not None and view in views:
            selected.append(row)
    total = len(selected)
    last_page = max(1, (total + PR_PAGE_SIZE - 1) // PR_PAGE_SIZE)
    raw_page = query.get("page", "")
    requested = int(raw_page.lstrip("0")[:16] or "0") if re.fullmatch(r"[0-9]+", raw_page) else 1
    page = max(1, min(last_page, requested))
    start = (page - 1) * PR_PAGE_SIZE
    return {
        "view": view,
        "months": index["months"],
        "counts": counts,
        "page": page,
        "lastPage": last_page,
        "total": total,
        "rows": [
            {key: row[key] for key in ("number", "mergedAt", "author", "outcome", "score")}
            for row in selected[start : start + PR_PAGE_SIZE]
        ],
    }
