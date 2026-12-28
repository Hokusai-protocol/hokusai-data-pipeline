"""HOK-3617: build the open agent rework dataset from a pinned snapshot.

Writes three files for one release:

* ``prs.csv.gz`` — one row per merged PR: repo, PR number, merge date, repo
  language, agent attribution, size bucket and ``cr-0.2.0`` outcomes at 14, 30
  and 60 days. No titles, bodies, diffs, SHAs or author identities.
* ``agent-month.csv`` — counts per agent and month, with the rate shown only
  where the cell clears the method's 250-PR threshold, plus one ``all`` row per
  agent carrying the repo-pooled ratio and interval from the method result.
* ``manifest.json`` — snapshot, method version, window, digests and row counts.

The 20 held-out training repos appear like any other repo; nothing marks them.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
from collections.abc import Sequence
from pathlib import Path

import pandas as pd

from src.arbiter import agent_reliability as ar

CELL_MIN_PRS = 250
PR_COLUMNS = [
    "repo",
    "pr_number",
    "merged_date",
    "language",
    "agent",
    "agents",
    "model",
    "signals",
    "attribution_confidence",
    "unknown_reason",
    "author_is_bot",
    "dependency_bot",
    "lines_touched",
    "size_bucket",
    "in_window",
    "eligible_30",
    "rework_14",
    "rework_30",
    "rework_60",
]


def _bool(value: bool) -> str:
    return "true" if value else "false"


def _outcome(resolved: bool, rework: bool) -> str:
    return _bool(rework) if resolved else ""


def load_rows(export: Path) -> pd.DataFrame:
    """Read the export keeping only public, text-free fields."""
    rows = []
    with open(export) as fh:
        for line in fh:
            r = json.loads(line)
            a, o = r["attribution"], r["outcomes"]
            row = {
                "repo": r["repo"],
                "pr": r["pr_number"],
                "merged_at": r["merged_at"],
                "attribution_version": a.get("version") or "",
                "agent": a.get("agent") or "",
                "agents": ";".join(a.get("agents") or []),
                "model": a.get("model") or "",
                "signals": ";".join(sorted(a.get("signals") or [])),
                "attribution_confidence": a.get("confidence") or "",
                "unknown_reason": a.get("unknownReason") or "",
                "bot": bool(r["bot"]),
                "dependency_bot": bool(r["dependency_bot"]),
            }
            for h in ar.HORIZONS:
                out = o.get(str(h)) or {}
                row[f"resolved_{h}"] = out.get("status") == "resolved"
                row[f"rework_{h}"] = bool(out.get("corrective"))
            rows.append(row)
    return pd.DataFrame(rows)


def build_prs(
    rows: pd.DataFrame, shapes: pd.DataFrame, languages: dict[str, str], window: tuple[str, str]
) -> pd.DataFrame:
    """Return the per-PR table in published column order."""
    df = rows.merge(shapes[["repo", "pr", "loc_touched"]], on=["repo", "pr"], how="left")
    merged = pd.to_datetime(df["merged_at"], utc=True, format="ISO8601")
    lo, hi = (pd.Timestamp(x, tz="UTC") for x in window)
    in_window = (merged >= lo) & (merged < hi)
    out = pd.DataFrame(
        {
            "repo": df["repo"],
            "pr_number": df["pr"],
            "merged_date": merged.dt.strftime("%Y-%m-%d"),
            "language": df["repo"].map(languages).fillna(""),
            "agent": df["agent"],
            "agents": df["agents"],
            "model": df["model"],
            "signals": df["signals"],
            "attribution_confidence": df["attribution_confidence"],
            "unknown_reason": df["unknown_reason"],
            "author_is_bot": df["bot"],
            "dependency_bot": df["dependency_bot"],
            "lines_touched": df["loc_touched"].astype("Int64"),
            "size_bucket": ar.size_bucket(df["loc_touched"]),
            "in_window": in_window,
            # Method v1 population: in window, not a dependency bot, resolved at 30
            # days, and not an unmarked bot (those are outside the comparison).
            "eligible_30": in_window
            & ~df["dependency_bot"]
            & df["resolved_30"]
            & ~((df["agent"] == "") & df["bot"]),
        }
    )
    for col in ("author_is_bot", "dependency_bot", "in_window", "eligible_30"):
        out[col] = out[col].map(_bool)
    for h in ar.HORIZONS:
        out[f"rework_{h}"] = [
            _outcome(s, c) for s, c in zip(df[f"resolved_{h}"], df[f"rework_{h}"])
        ]
    return out.sort_values(["repo", "pr_number"]).reset_index(drop=True)[PR_COLUMNS]


def build_agent_month(prs: pd.DataFrame, result: dict) -> pd.DataFrame:
    """Return counts per agent and month, with rates suppressed below the cell threshold."""
    e = prs[prs["eligible_30"] == "true"].copy()
    # In no group: the only mark is one an editor may have added by itself.
    e = e[e["unknown_reason"] != ar.UNRELIABLE]
    e["agent"] = e["agent"].replace("", "unmarked")
    e["month"] = e["merged_date"].str[:7]
    e["rw"] = e["rework_30"] == "true"
    rows = []
    for (agent, month), g in e.groupby(["agent", "month"]):
        n, k = len(g), int(g["rw"].sum())
        shown = n >= CELL_MIN_PRS
        rows.append(
            {
                "agent": agent,
                "month": month,
                "eligible_prs": n,
                "rework_30": k,
                "raw_rate_30": round(k / n, 5) if shown else "",
                "ratio_30": "",
                "ratio_30_low": "",
                "ratio_30_high": "",
                "leaderboard_eligible": "",
            }
        )
    stats = result["horizons"]["30"]["agents"]
    for agent, g in e.groupby("agent"):
        s = stats.get(agent, {})
        is_comp = agent == "unmarked"
        lo, hi = s.get("ratio_ci", [None, None])
        rows.append(
            {
                "agent": agent,
                "month": "all",
                "eligible_prs": len(g),
                "rework_30": int(g["rw"].sum()),
                "raw_rate_30": round(g["rw"].mean(), 5),
                "ratio_30": "" if is_comp else round(s["ratio"], 4),
                "ratio_30_low": "" if is_comp or lo is None else round(lo, 4),
                "ratio_30_high": "" if is_comp or hi is None else round(hi, 4),
                "leaderboard_eligible": "" if is_comp else _bool(s["leaderboard_eligible"]),
            }
        )
    return pd.DataFrame(rows).sort_values(["agent", "month"]).reset_index(drop=True)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_release(out_dir: Path, prs: pd.DataFrame, agent_month: pd.DataFrame, meta: dict) -> dict:
    """Write the release files deterministically and return the manifest."""
    out_dir.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    prs.to_csv(buf, index=False, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    raw = buf.getvalue().encode()
    gz = gzip.compress(raw, compresslevel=9, mtime=0)
    (out_dir / "prs.csv.gz").write_bytes(gz)
    am = agent_month.to_csv(index=False, lineterminator="\n").encode()
    (out_dir / "agent-month.csv").write_bytes(am)
    manifest = {
        **meta,
        "license": "CC-BY-4.0",
        "files": {
            "prs.csv.gz": {
                "rows": len(prs),
                "bytes": len(gz),
                "sha256": _digest(gz),
                "uncompressed_sha256": _digest(raw),
                "columns": PR_COLUMNS,
            },
            "agent-month.csv": {"rows": len(agent_month), "bytes": len(am), "sha256": _digest(am)},
        },
        "counts": {
            "repos": int(prs["repo"].nunique()),
            "prs": len(prs),
            "eligible_30": int((prs["eligible_30"] == "true").sum()),
            "named_agent_eligible_30": int(
                ((prs["eligible_30"] == "true") & (prs["agent"] != "")).sum()
            ),
        },
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    return manifest


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line entry point."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--export", type=Path, required=True)
    ap.add_argument("--corpus", type=Path, required=True)
    ap.add_argument("--languages", type=Path, required=True, help="TSV: repo<TAB>language")
    ap.add_argument("--method-result", type=Path, required=True)
    ap.add_argument("--snapshot", required=True)
    ap.add_argument("--release", required=True, help="release id, e.g. 2026-12")
    ap.add_argument("--languages-as-of", required=True)
    ap.add_argument("--attribution-version", required=True, help="protocol of the export")
    ap.add_argument("--replaces", help="release id this one corrects")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)

    result = json.loads(args.method_result.read_text())
    if ar.sha256(args.export) != result["inputs"]["export_sha256"]:
        raise SystemExit("The method result was computed from a different export")
    window = tuple(result["inputs"]["window"])
    languages = dict(
        line.rstrip("\n").split("\t", 1)
        for line in args.languages.read_text().splitlines()
        if "\t" in line
    )
    rows = load_rows(args.export)
    if set(rows["attribution_version"]) != {args.attribution_version}:
        raise SystemExit("The export was attributed under a different protocol version")
    shapes = ar.load_shapes(args.corpus, rows["repo"].unique())
    prs = build_prs(rows, shapes, languages, window)
    am = build_agent_month(prs, result)
    write_release(
        args.out,
        prs,
        am,
        {
            "release": args.release,
            "snapshot": args.snapshot,
            "method_version": result["method_version"],
            "attribution_version": args.attribution_version,
            **({"replaces": args.replaces} if args.replaces else {}),
            "label_definition": "cr-0.2.0",
            "window": {"merged_from": window[0], "merged_until": window[1]},
            "labels_as_of": "2026-10-01",
            "languages_as_of": args.languages_as_of,
            "export_sha256": result["inputs"]["export_sha256"],
        },
    )


if __name__ == "__main__":
    main()
